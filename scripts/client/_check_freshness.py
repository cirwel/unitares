#!/usr/bin/env python3
"""Check skill freshness against the content of the sources each skill cites.

A skill's frontmatter declares `last_verified` (when its content was last
reviewed), `freshness_days`, and the `source_files` its claims depend on. A
source is a whole file, or one part of it after `#`: `path.py#name` (a
top-level def, class or assignment; `Class.method` for a method) or
`path.md#Heading text` (that section). Cite the part a claim rests on and a
change elsewhere in the file does not stale the skill. Added 2026-10-14 after
three skills went stale on a 70-line change to a 3,000-line file they cited
whole (#2767).
Verification records live beside the skills as attestations (below). Two checks:

- STALE: a cited source's current content matches no digest on record for
  the current skill text (see Attestations below) and is not reached from one
  through a re-check recorded since (see Recorded transitions below), or a
  cited source has no recorded digest at all. The
  digest is computed from the file in the working tree, so the check needs no
  git history and gives the same answer in a fresh checkout, a shallow clone, a
  worktree, or an rsync copy. File mtime was the previous signal; every
  checkout rewrote it, so CI ran the calendar check only and five skills sat
  stale behind a green gate (2026-09-07). Commit dates were tried and rejected:
  the repository squash-merges, which stamps each landed change with its merge
  time, so a skill verified the day a change was authored would read stale the
  day the change merged.
- AGING: the skill was last verified longer ago than `freshness_days`, never
  below the FRESHNESS_FLOOR_DAYS floor, independent of any source.

Attestations
------------
`--stamp NAME [NAME ...]`, run after a skill's claims have been re-checked
against the changed sources, writes ONE NEW FILE per skill:

    skills/.attestations/<skill>/<YYYYMMDDTHHMMSSffffffZ>-<8 hex>.json
    {"schema": "unitares.skill_attestation.v1", "skill": ..., "verified_at":
     ISO-8601 UTC, "verified_date": "YYYY-MM-DD", "verifier": ...,
     "source_digests": {source: digest}, "skill_digest": digest of SKILL.md}

`skill_digest` (added 2026-09-24, optional for readers) names the skill text
the record certified. `superseded_digests` (added 2026-09-25, optional) lists,
per source whose content changed since the skill was last verified, the
digest it was last verified at, and only when the newest record certified
exactly the text being stamped, a best-effort sign that the verifier left the
wording alone (see Recorded transitions for what it cannot see): the stamp records that its verifier
re-checked the skill across that change. See Recorded transitions below.

`verifier` names who re-checked the claims: SKILL_ATTESTATION_VERIFIER when
it is set (for an agent, its name and what it re-checked, for example
`Claude (re-checked the dialectic claims against handlers.py)`); otherwise,
only for a person at a terminal (stdin is a TTY and no variable in
AGENT_ENV_MARKERS is set), the repository's git `user.name`. A stamp without
SKILL_ATTESTATION_VERIFIER is refused and writes nothing when there is no
terminal, when an agent harness's or CI runner's variable is set (CLAUDECODE,
CODEX_THREAD_ID, CODEX_CI, AI_AGENT or CI, each seen set by the harness it is
attributed to; see AGENT_ENV_MARKERS), or when git has no `user.name` to
record. The refusal names which of these it found. Agents on the operator's
machine commit under the operator's git identity, so before 2026-09-27 the
fallback recorded an agent's stamp as the operator's own re-check whenever the
agent left the variable unset, and until the markers were added an agent
whose harness gave its command a pseudo-terminal (Codex and Hermes both can)
still reached it.

It never edits SKILL.md. Until 2026-09-24 a stamp rewrote the `last_verified`
line and a `source_digests` block inside SKILL.md, and the skills manifest
hashed that file, so any two open pull requests that stamped conflicted on the
same lines: every merge put every other stamping PR back into conflict (five of
seven conflicted PRs that day conflicted only there). New files with unique
names cannot conflict, whoever writes them, from whichever harness.

A cited source is FRESH when its current digest equals the digest recorded
for it in any attestation whose `skill_digest` equals the current SKILL.md:
someone re-checked exactly this skill text against exactly that source
content. Only when no attestation certified the current text (a SKILL.md edit
not yet re-stamped, or records older than `skill_digest`) does the newest
attestation alone vouch, as before. The legacy frontmatter
`source_digests` block, which lives inside the current SKILL.md, also counts.
Until 2026-09-24 only the newest attestation (the lexically last file name)
counted, and that let a stamp mask a correct record: a branch cut from an
older master stamps the skill, recording OLD digests for sources it never
touched; the change to one of those sources merges first; the branch's
attestation then sorts newest and the skill reads STALE although an older
attestation records exactly the current content (observed on
unitares-governance after #2363 merged). Older records are scoped to the skill
text they certified because a digest verified for skill v1 says nothing about
v2: if v1 was stamped against source X, v2 against Y, and the source reverts
to X, v2 was never reviewed against X; nor does a v1 stamp from a concurrent
branch vouch for v2 because its file happens to sort newest.

Recorded transitions
--------------------
A digest certified for the current text also carries forward along the
transitions that stamps written after the current text's newest
certification recorded, even when those stamps certified another version of
the skill text. This is the base-merge case: a branch edits and
stamps a skill; master then changes a source the skill cites and re-stamps its
own version of the text; merging master brings in the new source content, and
the branch's text had only its own record, made against the old content, so
the skill read STALE until the branch re-stamped. Replaying the 19 failing
CI runs from 2026-09-24 20:40 to 09-25 08:05 UTC (6 branches), 29 of 65 STALE
sources had content some stamp had already recorded for another version of
the skill text: an upper bound on this class, since those records predate
transitions and whether a merge is relieved also depends on stamp order; the
other 36 were content no stamp had recorded.
Carrying forward accepts that someone re-checked the skill's claims across
that change. It gives up one pairing: the branch's own edits to the text
against master's change to the source. Nobody reviewed that pairing, and the
checker cannot see whether the two touch the same claim; AGING bounds how
long it can go unreviewed.
Only a recorded transition carries a digest forward, never a record's mere
existence. A stamp from a branch cut before the change records the OLD
content and no transition, and a source reverting to content some other text
was verified against has no transition from what the current text was
verified at, so neither case is accepted; nor is a transition recorded before the current
text was verified, which says nothing about it. That cut is by stamp time,
the only order the records carry: if the branch re-stamps its text AFTER
master's re-check and only then merges master, the records look exactly like
a re-check followed by an unstamped re-land, and the skill reads STALE until
re-stamped, as before. Relief comes when master's re-check is the later
stamp, the usual order for a branch stamped once and merged later. Content no stamp has recorded, such
as a branch's own unstamped change or both sides editing one file, is STALE
as before.
A stamp records a transition only when the newest record certified exactly
the text being stamped, so a re-check that rewrote the skill records none: the
wording it replaced did not survive the change. That is a best-effort reading
of the records, not of the edit: when a merge brought in another version's
record, a verifier who restores that version's text still records one, and a
later return of the wording they rejected is carried. That wording against
that change is the one pairing given up above, bounded by AGING.

The effective verified date, which drives AGING, comes from the same records
that vouch for source digests: the latest `verified_date` among them, or the
frontmatter `last_verified` if later. A newer stamp of different skill text
does not reset AGING for the text on disk. `.attestations/` is excluded from the skills
fingerprint (scripts/dev/skills_manifest.py), so the fingerprint moves only
when skill content moves. Old attestations can be removed with `--prune`,
which keeps the newest N per skill plus every record that still vouches for
the current SKILL.md text with a source digest no other kept record carries,
and every record inside the AGING window whose transition leads to a cited
source's current content; deleting a file never conflicts with another PR
adding one.

`--migrate` moves any `source_digests` block still in a SKILL.md frontmatter
into an attestation dated with that skill's `last_verified`.

Readers of the same format: this checker, the plugin repository's copy of it,
and the server's skills tool (src/mcp_handlers/introspection/skills.py). The
checker and the server share the vouching rule, src/skill_attestations.py.

A stamp made where a cited source is absent (another repository) carries that
source's digest forward only from an attestation that certified the current
skill text; otherwise the source is left unrecorded, so a stamp never certifies
edited prose against source content nobody reviewed it against.

Sources
-------
Cited paths are written from the projects directory (`unitares/src/x.py`,
`anima-mcp/...`). A path under `unitares/` resolves against this repository's
own root, so the check covers a worktree or clone whatever its directory is
called; before 2026-09-24 it resolved against the parent directory and passed
vacuously in any checkout not named `unitares`. Other repositories resolve
under the projects root, and one absent from this checkout is skipped and
counted in the report, not guessed. SKILL_FRESHNESS_AGE_ONLY=1 skips the source
check entirely.
"""

import argparse
import hashlib
import io
import json
import os
import secrets
import shlex
import subprocess
import sys
import tarfile
import tempfile
from datetime import datetime, timezone
from pathlib import Path

import yaml

# The vouching rule is shared with the server's `skills` tool
# (src/skill_attestations.py), so both read the same records the same way.
_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from src.skill_attestations import (  # noqa: E402
    ATTESTATIONS_DIR,
    DIGEST_HEX,  # hex chars of sha256 per digest: change detection, not authentication
    certified_attestations,
    find_attestation_regressions,
    load_attestations,
    skill_text_digest,
    vouching_attestations,
    vouching_date,
)

# Calendar-age floor (days). A skill's per-skill `freshness_days` is honored, but
# the effective AGING threshold is never below this floor -- so stable reference
# skills don't flip the whole gate red every couple of weeks on calendar time
# alone (the source-drift STALE check still fires on a real source change).
# Override with SKILL_FRESHNESS_FLOOR_DAYS.
FRESHNESS_FLOOR_DAYS = int(os.environ.get("SKILL_FRESHNESS_FLOOR_DAYS", "30"))

# Explicit override: calendar age only, no source check at all.
AGE_ONLY = os.environ.get("SKILL_FRESHNESS_AGE_ONLY") == "1"

ATTESTATION_SCHEMA = "unitares.skill_attestation.v1"
THIS_REPO_PREFIX = "unitares/"

RED = "\033[0;31m"
YELLOW = "\033[0;33m"
GREEN = "\033[0;32m"
NC = "\033[0m"

VERIFIER_ENV = "SKILL_ATTESTATION_VERIFIER"
STAMP_HINT = (f'{VERIFIER_ENV}="<who re-checked, and what>" '
              "scripts/client/check-skill-freshness.sh --stamp")

# Variables an agent harness or a CI runner sets in the shells it runs. A TTY
# on stdin alone does not mean a person: Codex's exec_command takes
# `tty: true` and Hermes' terminal tool takes `pty`, and either gives an
# agent's command a pseudo-terminal. Each entry is here because it was seen
# set, not because a harness might set it (checked 2026-09-27):
# CLAUDECODE=1 and AI_AGENT=claude-code_<version>_agent in a Claude Code Bash
# tool shell; CODEX_THREAD_ID=<thread id> and CODEX_CI=1 in the output of
# `env` in Codex session transcripts on the operator's machine (April to
# August 2026, with or without the seatbelt sandbox); AI_AGENT=hermes-agent in
# the command wrapper of Hermes' terminal tool
# (tools/environments/base_session_env.py); CI=true in this repository's Tests
# workflow on GitHub Actions, whose runner passes it on to its service
# containers in the job log.
AGENT_ENV_MARKERS: tuple[tuple[str, str], ...] = (
    ("CLAUDECODE", "Claude Code sets it in the shells it runs"),
    ("CODEX_THREAD_ID", "Codex sets it in the shells it runs"),
    ("CODEX_CI", "Codex sets it in the shells it runs"),
    ("AI_AGENT", "Claude Code and Hermes set it in the shells they run"),
    ("CI", "CI runners set it"),
)
# `CI=false` is how a person switches CI behaviour off in a terminal, so an
# empty, 0 or false value is not a marker.
_MARKER_OFF_VALUES = ("", "0", "false")


def content_digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()[:DIGEST_HEX]


# A source may name a part of a file after `#`: `path.py#name` is the
# top-level def, class or assignment called `name` (dotted for a method,
# `Class.method`), and `path.md#Heading text` is that section up to the next
# heading of the same or a higher level. Only that fragment is digested, so a
# change elsewhere in the file leaves the skill FRESH. A whole-file citation
# is the default and is unchanged. The anchor is part of the source key as
# recorded in attestations, so a narrowed citation is a new source.
ANCHOR_SEPARATOR = "#"


def split_anchor(src: str) -> tuple[str, str | None]:
    path, sep, anchor = src.partition(ANCHOR_SEPARATOR)
    return (path, anchor) if sep and anchor else (src, None)


def _python_fragment(text: str, anchor: str) -> str | None:
    import ast

    try:
        tree = ast.parse(text)
    except SyntaxError:
        return None
    lines = text.splitlines(keepends=True)
    parts = anchor.split(".")

    def _find(body, name):
        for node in body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                if node.name == name:
                    return node
            elif isinstance(node, (ast.Assign, ast.AnnAssign)):
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                if any(isinstance(t, ast.Name) and t.id == name for t in targets):
                    return node
        return None

    node = None
    body = tree.body
    for part in parts:
        node = _find(body, part)
        if node is None:
            return None
        body = getattr(node, "body", [])
    start = node.lineno
    for deco in getattr(node, "decorator_list", []):
        start = min(start, deco.lineno)
    return "".join(lines[start - 1 : node.end_lineno])


def _markdown_fragment(text: str, anchor: str) -> str | None:
    import re

    lines = text.splitlines(keepends=True)
    heading = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$")
    start = level = None
    for index, line in enumerate(lines):
        match = heading.match(line)
        if not match:
            continue
        if start is None:
            if match.group(2).strip() == anchor:
                start, level = index, len(match.group(1))
        elif len(match.group(1)) <= level:
            return "".join(lines[start:index])
    return "".join(lines[start:]) if start is not None else None


def fragment_text(path: Path, anchor: str) -> str | None:
    """The anchored fragment of `path`, or None when the anchor does not resolve."""
    text = path.read_text(encoding="utf-8", errors="replace")
    if path.suffix == ".py":
        return _python_fragment(text, anchor)
    if path.suffix in (".md", ".markdown"):
        return _markdown_fragment(text, anchor)
    return None


def source_digest(path: Path, anchor: str | None) -> str | None:
    """Digest of the cited source: the whole file, or its anchored fragment.

    None when an anchor names nothing in the file; the caller reports that as
    drift (the cited symbol or section is gone), not as fresh.
    """
    if anchor is None:
        return content_digest(path)
    fragment = fragment_text(path, anchor)
    if fragment is None:
        return None
    return hashlib.sha256(fragment.encode("utf-8")).hexdigest()[:DIGEST_HEX]


def resolve_source(root: str, projects_root: str, src: str) -> Path:
    """`unitares/...` resolves against this repository; anything else against
    the projects root. An `#anchor` suffix is not part of the path."""
    src, _ = split_anchor(src)
    if src.startswith(THIS_REPO_PREFIX):
        return Path(root) / src[len(THIS_REPO_PREFIX):]
    return Path(projects_root) / src


def parse_frontmatter(content: str) -> dict:
    """Parse YAML frontmatter from skill file."""
    if not content.startswith("---\n"):
        return {}
    end = content.find("\n---", 4)
    if end == -1:
        return {}
    fm = yaml.safe_load(content[4:end])
    if not isinstance(fm, dict):
        return {}

    # Accept both layouts: nested `metadata.unitares.*` and flat top-level keys.
    meta = fm.get("metadata", {}) or {}
    last_verified = meta.get("unitares.last_verified") or fm.get("last_verified")
    freshness_days = meta.get("unitares.freshness_days") or fm.get("freshness_days")

    if not last_verified or not freshness_days:
        return {}

    fm_sources = fm.get("source_files") or []
    fm_digests = fm.get("source_digests") or {}
    if not isinstance(fm_digests, dict):
        fm_digests = {}

    return {
        "last_verified": str(last_verified),
        "freshness_days": int(freshness_days),
        "source_files": [str(f) for f in fm_sources],
        "source_digests": {str(k): str(v) for k, v in fm_digests.items()},
    }


def load_source_files(skill_dir: Path, frontmatter_sources: list[str]) -> list[str]:
    """source_files from the .freshness.yaml sidecar, else from frontmatter."""
    sidecar = skill_dir / ".freshness.yaml"
    if sidecar.exists():
        data = yaml.safe_load(sidecar.read_text())
        if isinstance(data, dict):
            files = data.get("source_files", [])
            if files:
                return [str(f) for f in files]
    return list(frontmatter_sources)


def latest_attestation(skills_dir: Path, name: str) -> dict | None:
    """The newest readable attestation for a skill, or None."""
    records = load_attestations(skills_dir, name)
    return records[0] if records else None


def effective_record(skills_dir: Path, name: str, meta: dict,
                     skill_digest: str | None = None) -> tuple[str, dict[str, set[str]]]:
    """(verified date, accepted digests per source).

    Which attestations vouch for source digests:
      * if any attestation certified the CURRENT skill text (its `skill_digest`
        equals ``skill_digest``), exactly those do, whatever their age, and no
        other. A record made against different skill text never vouches while
        a record for this text exists: skill v2 was never reviewed against the
        source content that v1 was, even if the v1 stamp sorts newest;
      * otherwise the current text has never been certified (a SKILL.md edit
        not yet re-stamped, or records older than `skill_digest`), and the
        newest attestation alone vouches, the rule before 2026-09-24.
    The legacy frontmatter block, which lives inside the current SKILL.md,
    always counts.

    The date comes from the SAME records: the newest `verified_date` among
    the vouching attestations, or the frontmatter `last_verified` if later.
    A stale branch stamping different skill text more recently must not reset
    AGING for the text actually on disk, since nobody re-verified that text.
    """
    accepted: dict[str, set[str]] = {}
    for src, digest in meta["source_digests"].items():
        accepted.setdefault(src, set()).add(digest)
    records = load_attestations(skills_dir, name)
    for att in vouching_attestations(records, skill_digest):
        for src, digest in att["source_digests"].items():
            accepted.setdefault(str(src), set()).add(str(digest))
    date = vouching_date(records, skill_digest, meta["last_verified"])
    return date, accepted


def _transitions_of(record: dict) -> dict[str, tuple[str, list[str]]]:
    """source -> (digest re-checked at, digests it had been verified at), from
    one record's `superseded_digests`; a malformed field records nothing."""
    superseded = record.get("superseded_digests")
    if not isinstance(superseded, dict):
        return {}
    found: dict[str, tuple[str, list[str]]] = {}
    for src, olds in superseded.items():
        new = record["source_digests"].get(src)
        if new is not None and isinstance(olds, list):
            found[str(src)] = (str(new), [str(o) for o in olds])
    return found


def transition_records(skills_dir: Path, name: str,
                       skill_digest: str | None) -> list[tuple[Path, dict]]:
    """The attestation files whose recorded transitions may carry the current
    text forward: those written AFTER the newest record that certified it (or,
    if none did, after the newest record, which alone vouches then).

    A transition recorded before the current text was verified says nothing
    about it. Without this cut, v1 re-checked across x = 1 -> 2, the source
    reverted, v2 verified at x = 1, and the change re-landed unstamped would
    read FRESH on v1's old re-check. File names lead with a microsecond UTC
    timestamp, so name order is write order."""
    adir = skills_dir / ATTESTATIONS_DIR / name
    if not adir.is_dir():
        return []
    named: list[tuple[Path, dict]] = []
    for path in sorted(adir.glob("*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict) and isinstance(data.get("source_digests"), dict):
            named.append((path, data))
    if not named:
        return []
    certified = [path for path, data in named
                 if skill_digest is not None and data.get("skill_digest") == skill_digest]
    cutoff = max(certified) if certified else named[-1][0]
    return [(path, data) for path, data in named
            if path.name > cutoff.name and _transitions_of(data)]


def recorded_transitions(records: list[dict]) -> dict[str, dict[str, set[str]]]:
    """source -> digest it had been verified at -> digests a later stamp
    re-checked the skill against (each record's `superseded_digests`)."""
    edges: dict[str, dict[str, set[str]]] = {}
    for record in records:
        for src, (new, olds) in _transitions_of(record).items():
            for old in olds:
                edges.setdefault(src, {}).setdefault(old, set()).add(new)
    return edges


def last_verified_at(vouching: list[dict], meta: dict, src: str) -> set[str]:
    """The digest a source was last verified at for this text: the newest
    vouching record's, else the legacy frontmatter block's.

    Only this, never every digest the text was ever certified at, is what a
    stamp moves on from. Listing the older ones too would record transitions
    its verifier never checked (1 -> 3 when it saw 2 -> 3), and those would
    carry a text certified at 1 past a 1 -> 2 re-check that predates it."""
    for record in vouching:
        digest = record["source_digests"].get(src)
        if digest is not None:
            return {str(digest)}
    legacy = meta["source_digests"].get(src)
    return {legacy} if legacy else set()


def carried_forward(accepted: set[str], edges: dict[str, set[str]]) -> set[str]:
    """``accepted`` plus every digest reachable from it through recorded transitions."""
    reached = set(accepted)
    frontier = list(accepted)
    while frontier:
        for new in edges.get(frontier.pop(), ()):
            if new not in reached:
                reached.add(new)
                frontier.append(new)
    return reached


def carried_digest(skills_dir: Path, name: str, src: str, skill_digest: str) -> str | None:
    """The digest to carry into a new stamp for a source this checkout cannot
    see, so the stamp keeps the record made where the source was visible.

    Only records that certified the CURRENT skill text may supply it: carrying
    a digest from a record for other text would have the new stamp certify
    this prose against source content nobody reviewed it against. With no such
    record the source is left unrecorded, to be stamped where it is visible.

    It carries the digest the text was certified at, not one a recorded
    transition carried it to: where the source is not visible the stamp
    cannot tell which it is now. A text that was FRESH only through a
    transition and is re-stamped here therefore reads STALE once the source is
    visible again, and is re-stamped there, the cost before transitions.
    """
    for att in certified_attestations(load_attestations(skills_dir, name), skill_digest):
        digest = att["source_digests"].get(src)
        if digest is not None:
            return str(digest)
    return None


def check_skills(root: str, projects_root: str) -> int:
    skills_dir = Path(root) / "skills"
    has_stale = False

    for skill_dir in sorted(skills_dir.iterdir()):
        skill_file = skill_dir / "SKILL.md"
        if not skill_file.exists():
            continue

        skill_name = skill_dir.name
        meta = parse_frontmatter(skill_file.read_text())

        if not meta:
            print(f"  [{YELLOW}-{NC}] {skill_name}: no freshness metadata")
            continue

        skill_digest = skill_text_digest(skill_file)
        verified_date, accepted = effective_record(skills_dir, skill_name, meta, skill_digest)
        edges = recorded_transitions(
            [data for _, data in transition_records(skills_dir, skill_name, skill_digest)])

        # Anchor to UTC so a CI runner (UTC) and a local machine (e.g. Mountain
        # Time) agree about day boundaries.
        max_days = max(meta["freshness_days"], FRESHNESS_FLOOR_DAYS)
        verified_start = datetime.strptime(verified_date, "%Y-%m-%d").replace(tzinfo=timezone.utc)
        age_days = (datetime.now(timezone.utc) - verified_start).days

        drifts: list[tuple[str, str]] = []
        carried: list[str] = []
        absent = 0
        if not AGE_ONLY:
            for src in load_source_files(skill_dir, meta["source_files"]):
                full_path = resolve_source(root, projects_root, src)
                if not full_path.exists():
                    absent += 1
                    continue
                recorded = accepted.get(src)
                if not recorded:
                    drifts.append((src, "has no recorded digest"))
                    continue
                current = source_digest(full_path, split_anchor(src)[1])
                if current is None:
                    drifts.append((src, "anchor no longer resolves in the file"))
                    continue
                if current in recorded:
                    continue
                if current in carried_forward(recorded, edges.get(src, {})):
                    carried.append(src)
                    continue
                drifts.append((src, f"changed since {verified_date}: no attestation "
                                    "records its current content"))

        if drifts:
            for src, reason in drifts:
                print(f"  [{RED}STALE{NC}] {skill_name}: {src} {reason}")
            print(f"          re-check the claims that cite them, then: {STAMP_HINT} {skill_name}")
            has_stale = True
        elif age_days > max_days:
            print(f"  [{YELLOW}AGING{NC}] {skill_name}: verified {age_days} days ago (threshold: {max_days})")
            has_stale = True
        else:
            note = ""
            if carried:
                note += (f"; re-verified since for another version of this text: "
                         f"{', '.join(carried)}")
            if absent:
                note += f"; {absent} cited source(s) absent from this checkout, not covered"
            print(f"  [{GREEN}FRESH{NC}] {skill_name}: verified {age_days} days ago{note}")

    if has_stale:
        print()
        print("Some skills are stale. Re-check each one against the change it names, then --stamp it.")
        return 1
    return 0


def _interactive() -> bool:
    """stdin is a TTY. Most agent and CI shells have none; a harness that runs
    commands under a pseudo-terminal does, so see _not_a_person too."""
    try:
        return sys.stdin is not None and sys.stdin.isatty()
    except (OSError, ValueError):
        return False


def _agent_marker() -> tuple[str, str] | None:
    """The first AGENT_ENV_MARKERS variable set in this environment, with who
    is known to set it, or None."""
    for name, setter in AGENT_ENV_MARKERS:
        if os.environ.get(name, "").strip().lower() not in _MARKER_OFF_VALUES:
            return name, setter
    return None


def _not_a_person() -> list[str]:
    """Why this process is taken for an agent or a job rather than a person at
    a terminal; empty when it is taken for a person. A marker counts even when
    stdin is a terminal, since a pseudo-terminal gives an agent's shell one."""
    reasons: list[str] = []
    marker = _agent_marker()
    if marker:
        name, setter = marker
        reasons.append(f"{name} is set ({setter})")
    if not _interactive():
        reasons.append("stdin is not a terminal")
    return reasons


def _verifier(root: str) -> str | None:
    """Who is attesting: SKILL_ATTESTATION_VERIFIER, else, for a person at a
    terminal only, the git author identity. None when neither names anyone:
    without a terminal, or with an agent harness's marker set, the caller is an
    agent or a job, and git user.name names whoever configured git, so
    recording it would credit that person with the caller's re-check; at a
    terminal with no git user.name there is no name to record, and a record
    naming nobody is not an attestation."""
    explicit = os.environ.get(VERIFIER_ENV, "").strip()
    if explicit:
        return explicit
    if _not_a_person():
        return None
    try:
        name = subprocess.run(
            ["git", "-C", root, "config", "user.name"],
            capture_output=True, text=True, timeout=5, check=False,
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        name = ""
    return name or None


def write_attestation(skills_dir: Path, name: str, digests: dict[str, str],
                      verified_at: datetime, verifier: str,
                      skill_digest: str | None = None,
                      superseded: dict[str, list[str]] | None = None) -> Path:
    adir = skills_dir / ATTESTATIONS_DIR / name
    adir.mkdir(parents=True, exist_ok=True)
    # Microseconds keep file-name order chronological for stamps inside the
    # same second; every reader takes the lexically last file as the newest,
    # so the random suffix must never be the tie-breaker.
    stem = f"{verified_at.strftime('%Y%m%dT%H%M%S%fZ')}-{secrets.token_hex(4)}"
    path = adir / f"{stem}.json"
    record = {
        "schema": ATTESTATION_SCHEMA,
        "skill": name,
        "verified_at": verified_at.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "verified_date": verified_at.strftime("%Y-%m-%d"),
        "verifier": verifier,
        "source_digests": dict(sorted(digests.items())),
    }
    if skill_digest is not None:
        # The SKILL.md content this record certified. An older record keeps
        # vouching for its source digests only while the skill text is unchanged.
        record["skill_digest"] = skill_digest
    if superseded:
        # The change this verifier re-checked the skill across, per source.
        record["superseded_digests"] = dict(sorted(superseded.items()))
    path.write_text(json.dumps(record, indent=2) + "\n")
    return path


def stamp_skills(root: str, projects_root: str, names: list[str]) -> int:
    skills_dir = Path(root) / "skills"
    now = datetime.now(timezone.utc)
    verifier = _verifier(root)
    if verifier is None:
        reasons = _not_a_person()
        why = (",\n          and ".join(reasons) + ",\n"
               "          so the caller is taken for an agent or a job, and there the fallback,\n"
               "          git user.name, names whoever configured git, not whoever re-checked\n"
               "          the skill"
               if reasons else "stdin is a terminal but git user.name is not set")
        print(
            f"  [{RED}REFUSED{NC}] no attestation written: {VERIFIER_ENV} is not set and\n"
            f"          {why}. Name the verifier:\n"
            f'          {VERIFIER_ENV}="<agent or person> (re-checked <claims> against <change>)" \\\n'
            f"            scripts/client/check-skill-freshness.sh --stamp {' '.join(names)}",
            file=sys.stderr,
        )
        return 2
    if not os.environ.get(VERIFIER_ENV, "").strip():
        print(f"  verifier: {verifier} (git user.name; set {VERIFIER_ENV} to name someone else)")
    rc = 0
    for name in names:
        skill_dir = skills_dir / name
        skill_file = skill_dir / "SKILL.md"
        if not skill_file.exists():
            print(f"  [{RED}ERROR{NC}] {name}: no skills/{name}/SKILL.md")
            rc = 1
            continue
        meta = parse_frontmatter(skill_file.read_text())
        if not meta:
            print(f"  [{RED}ERROR{NC}] {name}: no freshness metadata to stamp")
            rc = 1
            continue
        skill_digest = skill_text_digest(skill_file)
        records = load_attestations(skills_dir, name)
        vouching = vouching_attestations(records, skill_digest)
        # A transition says the claims held across the change. Only a text the
        # verifier left alone can say that; the best sign the records give is
        # that the newest one certified exactly this text. Text edited in this
        # re-check, even back to wording certified earlier, then records none.
        # A merged-in record of another version defeats the sign (module
        # docstring, Recorded transitions).
        text_unchanged = bool(records) and records[0].get("skill_digest") == skill_digest
        _, accepted = effective_record(skills_dir, name, meta, skill_digest)
        digests: dict[str, str] = {}
        superseded: dict[str, list[str]] = {}
        absent: list[str] = []
        for src in load_source_files(skill_dir, meta["source_files"]):
            full_path = resolve_source(root, projects_root, src)
            if full_path.exists():
                digest = source_digest(full_path, split_anchor(src)[1])
                if digest is None:
                    absent.append(src)
                    continue
                digests[src] = digest
                # A change only if the content moved on from everything the
                # check accepts for this text (a return to content an older
                # certification recorded is not one). It records the change
                # from where the text was last verified, not all its history.
                prior = last_verified_at(vouching, meta, src)
                accepts = accepted.get(src, set()) | prior
                if text_unchanged and prior and digests[src] not in accepts:
                    superseded[src] = sorted(prior)
            elif (carried := carried_digest(skills_dir, name, src, skill_digest)) is not None:
                # Not verifiable from here; keep the record made where it was,
                # but only one made for this exact skill text.
                digests[src] = carried
            else:
                absent.append(src)
        path = write_attestation(skills_dir, name, digests, now, verifier, skill_digest,
                                 superseded)
        note = f", {len(absent)} absent source(s) left unrecorded" if absent else ""
        print(f"  stamped {name}: {path.relative_to(Path(root))}, {len(digests)} digest(s){note}")
    return rc


def strip_frontmatter_digests(content: str) -> str:
    """Remove a top-level `source_digests:` block from the frontmatter only."""
    if not content.startswith("---\n"):
        return content
    end = content.find("\n---", 4)
    if end == -1:
        return content
    lines = content[4:end].split("\n")
    kept: list[str] = []
    i = 0
    while i < len(lines):
        if lines[i].startswith("source_digests:"):
            i += 1
            while i < len(lines) and lines[i][:1] in (" ", "\t"):
                i += 1
            continue
        kept.append(lines[i])
        i += 1
    return "---\n" + "\n".join(kept) + content[end:]


def migrate_skills(root: str) -> int:
    """Move frontmatter `source_digests` blocks into attestations."""
    skills_dir = Path(root) / "skills"
    moved = 0
    for skill_dir in sorted(skills_dir.iterdir()):
        skill_file = skill_dir / "SKILL.md"
        if not skill_file.exists():
            continue
        content = skill_file.read_text()
        meta = parse_frontmatter(content)
        if not meta or not meta["source_digests"]:
            continue
        verified_at = datetime.strptime(meta["last_verified"], "%Y-%m-%d").replace(tzinfo=timezone.utc)
        # Persist the attestation FIRST, then strip SKILL.md: if the record
        # cannot be written, the frontmatter digests survive. The digest is of
        # the stripped bytes, computed in memory, which are the bytes written.
        stripped = strip_frontmatter_digests(content).encode("utf-8")
        stripped_digest = hashlib.sha256(stripped).hexdigest()[:DIGEST_HEX]
        path = write_attestation(skills_dir, skill_dir.name, meta["source_digests"],
                                 verified_at, "migrated from SKILL.md frontmatter",
                                 stripped_digest)
        skill_file.write_bytes(stripped)
        print(f"  migrated {skill_dir.name}: {len(meta['source_digests'])} digest(s) -> {path.relative_to(Path(root))}")
        moved += 1
    print(f"  {moved} skill(s) migrated")
    return 0


def _pairs(record: dict) -> set[tuple[str, str]]:
    return {(str(k), str(v)) for k, v in record.get("source_digests", {}).items()}


def _carries(path: Path) -> bool:
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return False
    return (isinstance(data, dict) and isinstance(data.get("source_digests"), dict)
            and bool(_transitions_of(data)))


def _transition_records(root: str, projects_root: str, skills_dir: Path, name: str) -> set[Path]:
    """Attestation files whose recorded transition leads to a cited source's
    current content, whichever skill text is on disk here.

    Not only the text in this checkout: an open branch holding another version
    of the skill may need the carrier as much, and a prune on master would
    otherwise delete it as soon as master re-stamped its own text directly.
    For a source absent from this checkout the current digest is unknown, so
    every such record with a transition for it is kept.

    Only records inside the AGING window count. A carrier helps a text only if
    it was written after that text's certification, and a text certified
    before the window reads AGING whatever carries it, so an older carrier can
    never make a skill FRESH; keeping it would stop prune removing any history
    for a skill whose sources keep changing. The window is this checkout's; a
    branch whose own text sets a longer one can lose a carrier it still
    needed, and then reads STALE and re-stamps, the cost before this existed."""
    adir = skills_dir / ATTESTATIONS_DIR / name
    try:
        meta = parse_frontmatter((skills_dir / name / "SKILL.md").read_text())
        sources = load_source_files(skills_dir / name, meta["source_files"]) if meta else []
    except (OSError, ValueError, TypeError, yaml.YAMLError):
        # Unreadable metadata (the check fails on it too): keep every record
        # that carries anything rather than stop halfway through a prune.
        return {path for path in adir.glob("*.json") if _carries(path)}
    if not meta:
        return set()
    max_days = max(meta["freshness_days"], FRESHNESS_FLOOR_DAYS)
    today = datetime.now(timezone.utc).date()
    carriers: list[tuple[Path, dict[str, tuple[str, list[str]]]]] = []
    for path in sorted(adir.glob("*.json")):
        try:
            data = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        if not (isinstance(data, dict) and isinstance(data.get("source_digests"), dict)):
            continue
        try:
            verified = datetime.strptime(str(data.get("verified_date")), "%Y-%m-%d").date()
        except ValueError:
            continue
        if (today - verified).days > max_days:
            continue
        if transitions := _transitions_of(data):
            carriers.append((path, transitions))
    edges: dict[str, dict[str, set[str]]] = {}
    for _, transitions in carriers:
        for src, (new, olds) in transitions.items():
            for old in olds:
                edges.setdefault(src, {}).setdefault(old, set()).add(new)
    needed: set[Path] = set()
    for src in sources:
        full_path = resolve_source(root, projects_root, src)
        current = (
            source_digest(full_path, split_anchor(src)[1]) if full_path.exists() else None
        )
        for path, transitions in carriers:
            if src not in transitions:
                continue
            new = transitions[src][0]
            if current is None or current in carried_forward({new}, edges.get(src, {})):
                needed.add(path)
    return needed


def plan_prune_attestations(
    root: str, projects_root: str, keep: int
) -> tuple[list[Path], int, int]:
    """Return ``(removable_paths, retained_count, carrying_count)`` using the exact
    retention rules of :func:`prune_attestations`, without deleting anything."""
    skills_dir = Path(root) / "skills"
    base = skills_dir / ATTESTATIONS_DIR
    keep = max(keep, 1)
    removable: list[Path] = []
    retained = carrying = 0
    if base.is_dir():
        for adir in sorted(p for p in base.iterdir() if p.is_dir()):
            skill_md = skills_dir / adir.name / "SKILL.md"
            paths = sorted(adir.glob("*.json"), reverse=True)
            kept = set(paths[:keep])
            if skill_md.is_file():
                current = skill_text_digest(skill_md)
                certified: list[tuple[Path, dict]] = []
                for path in paths:
                    try:
                        data = json.loads(path.read_text())
                    except (OSError, ValueError):
                        continue
                    if (isinstance(data, dict) and isinstance(data.get("source_digests"), dict)
                            and data.get("skill_digest") == current):
                        certified.append((path, data))
                if certified and not any(path in kept for path, _ in certified):
                    kept.add(certified[0][0])
                covered: set[tuple[str, str]] = set()
                for path, data in certified:
                    if path in kept:
                        covered |= _pairs(data)
                for path, data in certified:
                    if _pairs(data) - covered:
                        kept.add(path)
                        covered |= _pairs(data)
                carriers = _transition_records(root, projects_root, skills_dir, adir.name) - kept
                carrying += len(carriers)
            else:
                carriers = set()
            retained += max(0, len(kept) - min(keep, len(paths)))
            kept |= carriers
            for path in paths:
                if path not in kept:
                    removable.append(path)
    return removable, retained, carrying


def prune_attestations(root: str, projects_root: str, keep: int) -> int:
    """Delete all but the newest `keep` attestations per skill, never one
    that still vouches for the current skill text.

    While a record for the SKILL.md on disk exists, every such record vouches
    and no other does (src/skill_attestations.py), so file-name recency alone
    is not a safe pruning key. Beyond the newest `keep`, pruning retains the
    newest record that certified the current text, and every current-text
    record carrying a (source, digest) pair no retained current-text record
    carries. What goes is history for other skill text and current-text
    records whose every pair is covered elsewhere. That set is exactly what
    the mirror sync's direction guard (scripts/dev/skills_direction_guard.py)
    lets `rsync --delete` remove, so a prune never leaves the sync refusing,
    and a source whose digest is not visible here keeps its voucher too.
    A record whose recorded transition leads to a cited source's current
    content is kept as well, whatever text it certified, while it is inside
    the AGING window: a branch holding another version of the skill may
    depend on it (see _transition_records for the window's limit).
    """
    keep = max(keep, 1)
    removable, retained, carrying = plan_prune_attestations(root, projects_root, keep)
    for path in removable:
        path.unlink()
    removed = len(removable)
    note = f"; kept {retained} older record(s) that still vouch for the current text" if retained else ""
    if carrying:
        note += (f"; kept {carrying} record(s) whose re-check carries a source to its current "
                 "content, for any version of the text")
    print(f"  pruned {removed} attestation(s), kept the newest {keep} per skill{note}")
    return 0


def _git_bytes(root: str, *args: str) -> bytes | None:
    proc = subprocess.run(
        ["git", "-C", root, *args],
        capture_output=True, check=False,
    )
    return proc.stdout if proc.returncode == 0 else None


def _attestation_tree_blobs(root: str, tree_or_ref: str) -> dict[str, str]:
    """Map ``skills/.attestations/<skill>/<file>.json`` -> git blob OID."""
    raw = _git_bytes(root, "ls-tree", "-r", "-z", tree_or_ref, "--", f"skills/{ATTESTATIONS_DIR}")
    if not raw:
        return {}
    blobs: dict[str, str] = {}
    for entry in raw.split(b"\0"):
        if not entry or b"\t" not in entry:
            continue
        meta_b, rel_b = entry.split(b"\t", 1)
        rel = rel_b.decode("utf-8", "surrogateescape")
        if not rel.endswith(".json"):
            continue
        parts = meta_b.decode("ascii", "replace").split()
        # Regular files only (100644 / 100755); skip symlinks (120000).
        if len(parts) >= 3 and parts[1] == "blob" and parts[0].startswith("100"):
            blobs[rel] = parts[2]
    return blobs


def _extract_archive_paths(root: str, tree_or_ref: str, paths: list[str], dest_root: Path) -> bool:
    """Extract regular files under ``paths`` from ``tree_or_ref`` into ``dest_root`` via ``git archive``."""
    if not paths:
        return True
    proc = subprocess.run(
        ["git", "-C", root, "archive", "--format=tar", tree_or_ref, "--", *paths],
        capture_output=True, check=False,
    )
    if proc.returncode != 0:
        return False
    dest_resolved = dest_root.resolve()
    with tarfile.open(fileobj=io.BytesIO(proc.stdout), mode="r:") as tf:
        for member in tf.getmembers():
            if not member.isfile():
                continue
            rel = Path(member.name)
            if rel.is_absolute() or ".." in rel.parts:
                return False
            target = (dest_root / rel).resolve()
            try:
                target.relative_to(dest_resolved)
            except ValueError:
                return False
            extracted = tf.extractfile(member)
            if extracted is None:
                return False
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(extracted.read())
    return True


def _check_base_attestation_regressions(root: str, base_ref: str, tree_oid: str) -> int:
    """Fail when merging ``HEAD`` with ``base_ref`` would drop or weaken a
    vouching attestation that ``base_ref`` (and therefore the plugin mirror)
    already holds.

    Reuses the exact ``find_attestation_regressions`` invariant enforced by
    ``scripts/dev/skills_direction_guard.py``. Fast-paths without extracting
    blobs when every base attestation blob is unchanged in ``tree_oid``, and
    scopes extraction via ``git archive`` to only skills with changed blobs.
    """
    base_blobs = _attestation_tree_blobs(root, base_ref)
    if not base_blobs:
        return 0
    merged_blobs = _attestation_tree_blobs(root, tree_oid)
    att_prefix = f"skills/{ATTESTATIONS_DIR}/"
    affected_skills: set[str] = set()
    for rel, oid in base_blobs.items():
        if merged_blobs.get(rel) != oid and rel.startswith(att_prefix):
            parts = rel[len(att_prefix):].split("/", 1)
            if len(parts) == 2 and parts[0]:
                affected_skills.add(parts[0])
    if not affected_skills:
        return 0

    with tempfile.TemporaryDirectory(prefix="unitares-attest-regress-") as tmpdir:
        tmp_root = Path(tmpdir)
        merged_root = tmp_root / "merged"
        base_root = tmp_root / "base"
        merged_skills = merged_root / "skills"
        base_skills = base_root / "skills"
        merged_skills.mkdir(parents=True)
        base_skills.mkdir(parents=True)

        base_archive_paths = [
            f"{att_prefix}{skill}" for skill in sorted(affected_skills)
        ]
        if not _extract_archive_paths(root, base_ref, base_archive_paths, base_root):
            print(
                f"  [{RED}ERROR{NC}] attestation regression check unavailable: "
                f"could not read base attestations from {base_ref}",
                file=sys.stderr,
            )
            return 2

        # Determine which affected skills still exist (as regular files) in tree_oid.
        merged_entries_raw = _git_bytes(root, "ls-tree", "-r", "-z", tree_oid, "--", "skills")
        merged_archive_paths: list[str] = []
        if merged_entries_raw:
            wanted_mds = {f"skills/{skill}/SKILL.md" for skill in affected_skills}
            wanted_prefixes = tuple(f"{att_prefix}{skill}/" for skill in affected_skills)
            for entry in merged_entries_raw.split(b"\0"):
                if not entry or b"\t" not in entry:
                    continue
                meta_b, rel_b = entry.split(b"\t", 1)
                parts = meta_b.decode("ascii", "replace").split()
                if len(parts) < 3 or parts[1] != "blob" or not parts[0].startswith("100"):
                    continue
                rel = rel_b.decode("utf-8", "surrogateescape")
                if rel in wanted_mds or (rel.startswith(wanted_prefixes) and rel.endswith(".json")):
                    merged_archive_paths.append(rel)

        if merged_archive_paths and not _extract_archive_paths(
            root, tree_oid, merged_archive_paths, merged_root
        ):
            print(
                f"  [{RED}ERROR{NC}] attestation regression check unavailable: "
                f"could not read merged skill files from {tree_oid[:12]}",
                file=sys.stderr,
            )
            return 2

        regressions = find_attestation_regressions(
            merged_skills,
            base_skills,
            dst_label=f"base ({base_ref})",
            src_label="merged",
        )
        if not regressions:
            return 0

        offending = sorted({
            f"{att_prefix}{skill}/{filename}"
            for skill, filename, _ in regressions
            if filename != "SKILL.md"
        })
        checkout_ref = "origin/master" if base_ref == "HEAD^1" else base_ref
        print(
            f"  [{RED}FAIL{NC}] Attestation regression against {base_ref} "
            "(would block plugin mirror sync):"
        )
        for _, _, reason in regressions:
            print(f"    {reason}")
        if offending:
            quoted_paths = " ".join(shlex.quote(p) for p in offending)
            print()
            print(
                "  Restore the deleted/modified base attestation(s) and commit instead of "
                "hand-editing merged records (use `--prune` to prune safely):"
            )
            print(f"    git checkout {shlex.quote(checkout_ref)} -- {quoted_paths}")
        return 1


def check_merged_skills(root: str, projects_root: str, base_ref: str) -> int:
    """Check working-tree freshness, base attestation retention, and merged freshness.

    CI evaluates skill freshness on the PR merge commit (``refs/pull/N/merge``),
    so a branch that passes locally can still fail CI when ``base_ref`` also
    edited a cited source file, and deleting a vouching attestation from
    ``base_ref`` would break post-merge plugin mirror sync. Uses read-only
    ``git merge-tree --write-tree`` (or ``HEAD^{tree}`` when ``base_ref`` is
    already an ancestor of ``HEAD``) without touching the working tree or index.
    """
    rc = check_skills(root, projects_root)
    if rc != 0:
        return rc

    if _git_bytes(root, "rev-parse", "--verify", "--quiet", f"{base_ref}^{{commit}}") is None:
        print(
            f"  [{RED}ERROR{NC}] merged freshness check unavailable: ref {base_ref!r} could not be resolved",
            file=sys.stderr,
        )
        return 2

    head_tree_bytes = _git_bytes(root, "rev-parse", "--verify", "--quiet", "HEAD^{tree}")
    is_ancestor = subprocess.run(
        ["git", "-C", root, "merge-base", "--is-ancestor", base_ref, "HEAD"],
        capture_output=True, check=False,
    ).returncode == 0
    if is_ancestor and head_tree_bytes is not None:
        tree_oid = head_tree_bytes.decode("ascii", "replace").strip()
    else:
        merge_proc = subprocess.run(
            ["git", "-C", root, "merge-tree", "--write-tree", base_ref, "HEAD"],
            capture_output=True, text=True, check=False,
        )
        if merge_proc.returncode != 0:
            if merge_proc.returncode == 1:
                print(f"  [{YELLOW}WARN{NC}] merged freshness check skipped: HEAD conflicts with {base_ref}")
                return 0
            print(
                f"  [{RED}ERROR{NC}] merged freshness check unavailable "
                f"(git merge-tree exit {merge_proc.returncode}; needs git 2.38+)",
                file=sys.stderr,
            )
            return 2
        tree_oid = merge_proc.stdout.splitlines()[0].strip() if merge_proc.stdout else ""
    if not tree_oid:
        return 0

    regress_rc = _check_base_attestation_regressions(root, base_ref, tree_oid)
    if regress_rc != 0:
        return regress_rc

    if head_tree_bytes is not None and head_tree_bytes.decode("ascii", "replace").strip() == tree_oid:
        return 0

    skill_paths_raw = _git_bytes(root, "ls-tree", "-r", "--name-only", tree_oid, "skills")
    if not skill_paths_raw:
        return 0

    with tempfile.TemporaryDirectory(prefix="unitares-skill-merge-") as tmpdir:
        tmp_root = Path(tmpdir)
        for rel in skill_paths_raw.decode("utf-8", "replace").splitlines():
            rel = rel.strip()
            if not rel:
                continue
            blob = _git_bytes(root, "show", f"{tree_oid}:{rel}")
            if blob is None:
                continue
            dest = tmp_root / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(blob)

        cited_local: set[str] = set()
        skills_dir = tmp_root / "skills"
        if skills_dir.is_dir():
            for skill_dir in sorted(skills_dir.iterdir()):
                skill_file = skill_dir / "SKILL.md"
                if not skill_file.exists():
                    continue
                meta = parse_frontmatter(skill_file.read_text())
                if not meta:
                    continue
                for src in load_source_files(skill_dir, meta["source_files"]):
                    raw_path, _ = split_anchor(src)
                    if raw_path.startswith(THIS_REPO_PREFIX):
                        cited_local.add(raw_path[len(THIS_REPO_PREFIX):])

        for rel in sorted(cited_local):
            blob = _git_bytes(root, "show", f"{tree_oid}:{rel}")
            if blob is None:
                continue
            dest = tmp_root / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(blob)

        print(f"Checking merged skill freshness against {base_ref} (simulated merge {tree_oid[:12]})...")
        merged_rc = check_skills(str(tmp_root), projects_root)
        if merged_rc != 0:
            print()
            print(
                f"Merged freshness check against {base_ref} failed: CI's merge commit would be "
                f"STALE. Merge {base_ref} locally, re-check the cited claims, and --stamp before pushing."
            )
        return merged_rc


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("root", help="repository root; skills live in <root>/skills")
    parser.add_argument("projects_root", help="directory other repositories' cited paths are relative to")
    group = parser.add_mutually_exclusive_group()
    group.add_argument(
        "--stamp", nargs="+", metavar="SKILL",
        help=("write a new attestation with today's date and current source digests; "
              f"the verifier is ${VERIFIER_ENV}, or git user.name only when stdin is a "
              "terminal and no agent-harness or CI variable ("
              + ", ".join(name for name, _ in AGENT_ENV_MARKERS)
              + ") is set (without a name from either, the stamp is refused)"),
    )
    group.add_argument("--migrate", action="store_true",
                       help="move frontmatter source_digests blocks into attestations")
    group.add_argument("--prune", type=int, metavar="KEEP",
                       help="keep only the newest KEEP attestations per skill")
    group.add_argument("--merged-with", metavar="REF",
                       help=("also check freshness on a read-only simulated merge of REF into HEAD "
                             "(catches CI merge-commit staleness before pushing)"))
    args = parser.parse_args(argv)
    if args.stamp:
        return stamp_skills(args.root, args.projects_root, args.stamp)
    if args.migrate:
        return migrate_skills(args.root)
    if args.prune is not None:
        return prune_attestations(args.root, args.projects_root, args.prune)
    if args.merged_with:
        return check_merged_skills(args.root, args.projects_root, args.merged_with)
    return check_skills(args.root, args.projects_root)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
