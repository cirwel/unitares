"""Which skill attestations vouch for the skill text on disk.

Re-verifying a skill writes an attestation file,
`skills/.attestations/<skill>/<YYYYMMDDTHHMMSSffffffZ>-<8 hex>.json`, instead of
editing SKILL.md (format and writer: scripts/client/_check_freshness.py). A
record may carry `skill_digest`, the digest of the SKILL.md content it
certified. One rule decides which records speak for the CURRENT text, and
three readers apply it: the CI freshness checker (source digests, the AGING
date, and base-branch attestation regressions), the server's `skills` tool
(the served `last_verified`, `version` and `stale`), and the plugin mirror
sync guard (`scripts/dev/skills_direction_guard.py`). They share this module
so the rule cannot drift between them.

THE RULE: if any attestation certified the current text (its `skill_digest`
equals the current SKILL.md's digest), exactly those vouch, whatever their age.
Otherwise the current text has never been certified (a SKILL.md edit not yet
re-stamped, or records older than `skill_digest`), and the newest attestation
alone vouches, the rule before 2026-09-24. A record for other skill text never
vouches while one for this text exists: skill v2 was never reviewed against
what v1 was reviewed against, even when a v1 stamp from a stale branch sorts
newest.

Standard library only: the checker runs this outside the server's environment.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

ATTESTATIONS_DIR = ".attestations"

# Hex characters of sha256 kept per digest. Change detection, not
# authentication. Source digests use the same width.
DIGEST_HEX = 16


def skill_text_digest(skill_md: Path) -> str:
    """Digest of a SKILL.md as recorded in an attestation's `skill_digest`."""
    return hashlib.sha256(skill_md.read_bytes()).hexdigest()[:DIGEST_HEX]


def load_attestations(skills_root: Path, name: str) -> list[dict]:
    """Every readable attestation for a skill, newest first.

    Newest means the lexically last file name, which leads with a microsecond
    UTC timestamp. Unreadable files and records without a `source_digests`
    map are skipped.
    """
    adir = skills_root / ATTESTATIONS_DIR / name
    if not adir.is_dir():
        return []
    records: list[dict] = []
    for path in sorted((p for p in adir.glob("*.json") if p.is_file()), reverse=True):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict) and isinstance(data.get("source_digests"), dict):
            records.append(data)
    return records


def certified_attestations(records: list[dict], skill_digest: str | None) -> list[dict]:
    """The records that certified exactly the current skill text."""
    if skill_digest is None:
        return []
    return [r for r in records if r.get("skill_digest") == skill_digest]


def vouching_attestations(records: list[dict], skill_digest: str | None) -> list[dict]:
    """The records that speak for the current skill text (see THE RULE)."""
    return certified_attestations(records, skill_digest) or records[:1]


def vouching_date(records: list[dict], skill_digest: str | None,
                  floor: str | None = None) -> str | None:
    """Newest `verified_date` among the vouching records, or ``floor`` (the
    frontmatter `last_verified`) if that is later."""
    date = floor
    for record in vouching_attestations(records, skill_digest):
        verified = record.get("verified_date")
        if isinstance(verified, str) and verified and (date is None or verified > date):
            date = verified
    return date


def _attestation_pairs(record: dict) -> set[tuple[str, str]]:
    digests = record.get("source_digests")
    if not isinstance(digests, dict):
        return set()
    return {(str(k), str(v)) for k, v in digests.items()}


def find_attestation_regressions(
    src: Path,
    dst: Path,
    *,
    dst_label: str = "mirror",
    src_label: str = "canonical",
) -> list[tuple[str, str, str]]:
    """Return ``(skill, filename, reason)`` for attestations in ``dst`` that
    ``src`` would lose by overwriting or pruning it.

    Shared by the plugin mirror sync guard (``src=canonical``, ``dst=mirror``)
    and PR-time merged freshness checks (``src=merged``, ``dst=base``), so a PR
    cannot merge an attestation deletion or in-place edit that plugin sync
    would later refuse.

    A record in ``dst`` blocks when any of the following holds:

      * ``src`` holds a same-named file with differing bytes (attestations are
        immutable append-only records; in-place edits are refused, naming any
        dropped current-text source digests when applicable);
      * it is missing from ``src`` and lexically NEWER than ``src``'s newest
        valid attestation record for that skill (names lead with a microsecond
        UTC timestamp, so name order is time order);
      * it is missing from ``src``, certified ``src``'s CURRENT skill text (its
        ``skill_digest`` matches ``src``'s ``SKILL.md``), and records a
        ``(source, digest)`` pair that no record in ``src`` for that text
        records;
      * either side's ``SKILL.md`` or attestation file cannot be read.

    Older records in ``dst`` that no longer carry uncovered current-text
    evidence are safe to remove (the exact set ``--prune`` deletes). A skill
    absent from ``src`` (no ``<skill>/SKILL.md``) is out of scope because
    ``src`` owns which skills exist.
    """
    blocked: list[tuple[str, str, str]] = []
    dst_root = dst / ATTESTATIONS_DIR
    if not dst_root.is_dir():
        return blocked
    for adir in sorted(p for p in dst_root.iterdir() if p.is_dir()):
        src_md = src / adir.name / "SKILL.md"
        if not src_md.exists():
            continue
        try:
            current = skill_text_digest(src_md) if src_md.is_file() else None
        except OSError:
            blocked.append((
                adir.name,
                "SKILL.md",
                f"{adir.name}: {src_label} SKILL.md is unreadable, cannot compare",
            ))
            continue
        src_dir = src / ATTESTATIONS_DIR / adir.name
        src_files = (
            {p.name: p for p in src_dir.glob("*.json") if p.is_file()}
            if src_dir.is_dir() else {}
        )
        valid_src_records: list[dict] = []
        valid_src_names: list[str] = []
        for name, path in sorted(src_files.items(), reverse=True):
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if isinstance(data, dict) and isinstance(data.get("source_digests"), dict):
                valid_src_records.append(data)
                valid_src_names.append(name)
        src_newest = max(valid_src_names, default="")
        covered: set[tuple[str, str]] = set()
        for record in certified_attestations(valid_src_records, current):
            covered |= _attestation_pairs(record)
        for dst_file in sorted(p for p in adir.glob("*.json") if p.is_file()):
            src_match = src_files.get(dst_file.name)
            modified_in_place = False
            if src_match is not None:
                try:
                    dst_bytes = dst_file.read_bytes()
                    src_bytes = src_match.read_bytes()
                except OSError:
                    blocked.append((
                        adir.name,
                        dst_file.name,
                        f"{adir.name}: {dst_label} attestation {dst_file.name} is unreadable, cannot compare",
                    ))
                    continue
                if src_bytes == dst_bytes:
                    continue
                modified_in_place = True
            elif dst_file.name > src_newest:
                blocked.append((
                    adir.name,
                    dst_file.name,
                    f"{adir.name}: {dst_label} attestation {dst_file.name} is newer than any "
                    f"{src_label} record",
                ))
                continue
            if not modified_in_place and current is None:
                continue
            try:
                record = json.loads(dst_file.read_text(encoding="utf-8"))
            except OSError:
                blocked.append((
                    adir.name,
                    dst_file.name,
                    f"{adir.name}: {dst_label} attestation {dst_file.name} is unreadable, cannot compare",
                ))
                continue
            except ValueError:
                record = None
            if (
                current is not None
                and isinstance(record, dict)
                and record.get("skill_digest") == current
            ):
                lost = sorted(src_name for src_name, _ in _attestation_pairs(record) - covered)
                if lost:
                    blocked.append((
                        adir.name,
                        dst_file.name,
                        f"{adir.name}: {dst_label} attestation {dst_file.name} certifies the current "
                        f"skill text and is the only record of {', '.join(lost)}",
                    ))
                    continue
            if modified_in_place:
                blocked.append((
                    adir.name,
                    dst_file.name,
                    f"{adir.name}: {dst_label} attestation {dst_file.name} was modified in place "
                    "(attestations are append-only)",
                ))
    return blocked


def attestation_regressions(
    src: Path,
    dst: Path,
    *,
    dst_label: str = "mirror",
    src_label: str = "canonical",
) -> list[str]:
    """Formatted blocking reasons from :func:`find_attestation_regressions`."""
    return [
        reason
        for _, _, reason in find_attestation_regressions(
            src, dst, dst_label=dst_label, src_label=src_label
        )
    ]
