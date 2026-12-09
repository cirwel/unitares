"""``screen``: frame, archive, matcher, nomination, packets, dossiers and selection lists.

Sections 4 and 5 of the registered protocol, and the Section 12 screening
contract. Offline: local Git objects and the frozen archive only.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Sequence

from scripts.eval.cross_review_study import gitsrc, material as mat, sources
from scripts.eval.cross_review_study.core import (
    CONTEXT_LINES,
    EXCLUDED_PRS,
    FAMILIES,
    JUDGE_MESSAGE_CAP,
    PINS,
    REPO_SLUG,
    REVIEWER_MESSAGE_CAP,
    SNAPSHOT,
    TEST_CONTEXT_LINES,
    VISIT_ORDER,
    WINDOW_START,
    J,
    SpecGap,
    StudyError,
    artifact_id,
    check_id_collisions,
    h_sort_key,
    id_derivations,
    inventory_entry,
    load_input_json,
    load_input_jsonl,
    private_subdir,
    reviewer_message,
    sha256_bytes,
    write_json_file,
    write_jsonl_file,
)
from scripts.eval.cross_review_study.matcher import Matcher, expand_matcher, matcher_sha256, \
    sha_inventory_readings

REPO_ROOT = Path(__file__).resolve().parents[3]

SUFFIXES = (".py", ".ex", ".exs", ".sh", ".js", ".jsx", ".ts", ".tsx")
EXCLUDED_COMPONENTS = frozenset({
    "test", "tests", "__tests__", "spec", "specs", "fixtures", "__fixtures__", "snapshots",
    "__snapshots__", "vendor", "vendored", "third_party", "node_modules", "dist", "build",
    "generated", "gen", "migrations",
})
EXCLUDED_BASENAME = re.compile(r"^(test_|conftest\.)|(_test|_spec|\.test|\.spec|\.min|\.generated)\.[^.]+$",
                               re.IGNORECASE)
GENERATED_MARKERS = ("@generated", "code generated", "do not edit")
#: Section 5 "test directory or test basename predicates": the subset of
#: Section 4's lists that names tests without doubt. The rest of the Section 4
#: lists are checked separately and refuse if they would change the excerpt.
TEST_COMPONENTS = frozenset({"test", "tests", "__tests__", "spec", "specs"})
TEST_BASENAME = re.compile(r"^(test_|conftest\.)|(_test|_spec|\.test|\.spec)\.[^.]+$", re.IGNORECASE)
ACCEPTED_MODES = ("100644", "100755")

ARCHIVE_FIELDS = {
    "repo": (str, False), "pr": (int, False), "landing": (str, False), "title": (str, True),
    "body": (str, True), "head_branch": (str, True), "head_oid": (str, True),
    "base_oid": (str, True), "commit_trailers": (list, False), "author_logins": (list, False),
    "author_emails": (list, False), "patch_locator": (str, True),
}


# ---------------------------------------------------------------------------
# Frame
# ---------------------------------------------------------------------------


@dataclass
class Landing:
    sha: str
    parents: list[str]
    pr: int | None
    epoch: int
    message: str
    order: int  # position in first-parent history, oldest first

    @property
    def subject(self) -> str:
        return self.message.split("\n", 1)[0]


@dataclass
class Frame:
    snapshot: str
    in_window: list[Landing]
    numbered: list[Landing]  # single-parent with terminal PR, in window
    units: dict[int, Landing]  # source units by PR number
    excluded: dict[int, str]  # PR -> reason (duplicate, excluded_pr)
    by_sha: dict[str, Landing]
    #: Source units that are duplicates only under a broader reading of "duplicate
    #: PR numbers" (counting numbered merges or pre-window landings). Using one
    #: refuses (Section 4.1 does not say which landings the count covers).
    ambiguous: dict[int, str] = field(default_factory=dict)
    #: Every in-window first-parent landing with a terminal PR number, merges included.
    numbered_any: list[Landing] = field(default_factory=list)

    def certain_units(self) -> list[Landing]:
        return [l for pr, l in sorted(self.units.items()) if pr not in self.ambiguous]


def enumerate_frame(repo: str, snapshot: str = SNAPSHOT) -> Frame:
    if not gitsrc.commit_exists(repo, snapshot):
        raise StudyError(f"snapshot {snapshot} is not a local commit", path=repo)
    shas = gitsrc.first_parent_shas(repo, snapshot)
    commits = gitsrc.read_commits(repo, shas)
    window_epoch = int(WINDOW_START.timestamp())
    ordered = list(reversed(shas))
    in_window: list[Landing] = []
    all_counts: dict[int, int] = {}
    for order, sha in enumerate(ordered):
        commit = commits[sha]
        if commit.committer_epoch < window_epoch:
            subject = commit.message.split(b"\n", 1)[0].decode("utf-8", "replace")
            pr = sources.terminal_pr(subject)
            if pr is not None:
                all_counts[pr] = all_counts.get(pr, 0) + 1
            continue
        try:
            message = commit.message.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise StudyError(f"commit {sha} message is not UTF-8") from exc
        subject = message.split("\n", 1)[0]
        landing = Landing(sha, commit.parents, sources.terminal_pr(subject), commit.committer_epoch,
                          message, order)
        in_window.append(landing)
        if landing.pr is not None:
            all_counts[landing.pr] = all_counts.get(landing.pr, 0) + 1
    numbered = [l for l in in_window if len(l.parents) == 1 and l.pr is not None]
    numbered_any = [l for l in in_window if l.pr is not None]
    counts: dict[int, int] = {}
    for landing in numbered:
        counts[landing.pr] = counts.get(landing.pr, 0) + 1
    any_counts: dict[int, int] = {}
    for landing in numbered_any:
        any_counts[landing.pr] = any_counts.get(landing.pr, 0) + 1
    units: dict[int, Landing] = {}
    excluded: dict[int, str] = {}
    ambiguous: dict[int, str] = {}
    for landing in numbered:
        if counts[landing.pr] > 1:
            excluded[landing.pr] = "duplicate_pr_number"
        elif landing.pr in EXCLUDED_PRS:
            excluded[landing.pr] = "excluded_pr"
        else:
            units[landing.pr] = landing
            if any_counts[landing.pr] > 1:
                ambiguous[landing.pr] = "also numbered on an in-window merge"
            elif all_counts[landing.pr] > 1:
                ambiguous[landing.pr] = "also numbered on a pre-window landing"
    return Frame(snapshot, in_window, numbered, units, excluded,
                 {l.sha: l for l in in_window}, ambiguous, numbered_any)


def refuse_ambiguous_unit(frame: Frame, pr: int) -> None:
    if pr in frame.ambiguous:
        raise SpecGap("Section 4.1, Source unit: duplicate PR numbers",
                      f"PR {pr} lands once as an in-window single-parent landing but is "
                      f"{frame.ambiguous[pr]}; the text does not say whether such a number is a "
                      "duplicate")


# ---------------------------------------------------------------------------
# PR archive (Section 12 data contract) and archive check (Section 4)
# ---------------------------------------------------------------------------


@dataclass
class Archive:
    root: Path
    rows: dict[int, dict[str, Any]]
    inventory: dict[str, Any]
    digest: dict[str, Any]
    patch_status: dict[str, str]  # locator -> "ok" or failure reason


def _validate_row(row: Any, number: int, path: Path) -> dict[str, Any]:
    if not isinstance(row, dict) or set(row) != set(ARCHIVE_FIELDS):
        raise StudyError(f"row {number}: fields must be exactly {sorted(ARCHIVE_FIELDS)}", path=path)
    for name, (kind, nullable) in ARCHIVE_FIELDS.items():
        value = row[name]
        if value is None and nullable:
            continue
        if kind is int and (not isinstance(value, int) or isinstance(value, bool)):
            raise StudyError(f"row {number}: {name} must be an integer", path=path)
        if kind is str and not isinstance(value, str):
            raise StudyError(f"row {number}: {name} must be a string", path=path)
        if kind is list and (not isinstance(value, list) or not all(isinstance(v, str) for v in value)):
            raise StudyError(f"row {number}: {name} must be an array of strings", path=path)
    for name in ("landing", "base_oid", "head_oid"):
        value = row[name]
        if value is not None and not re.fullmatch(r"[0-9a-f]{40}", value):
            raise StudyError(f"row {number}: {name} must be a full native Git object ID", path=path)
    return row


def load_archive(root: str | Path, frame: Frame) -> Archive:
    """``A`` holds ``rows.jsonl`` (archive rows) and ``inventory.json`` (patch inventory).

    The row fields are the Section 12 PR archive contract; the inventory is a
    nested inventory mapping each declared ``patch_locator`` to
    ``{path, bytes, sha256}``. An explicitly empty export has an empty
    ``rows.jsonl`` and ``{}`` inventory.
    """
    base = Path(root)
    rows_path = base / "rows.jsonl"
    inventory_path = base / "inventory.json"
    if not rows_path.is_file() or not inventory_path.is_file():
        raise StudyError("archive must contain rows.jsonl and inventory.json", path=base)
    inventory = load_input_json(inventory_path)
    if not isinstance(inventory, dict):
        raise StudyError("inventory must be an object", path=inventory_path)
    rows: dict[int, dict[str, Any]] = {}
    for number, raw in enumerate(load_input_jsonl(rows_path), start=1):
        row = _validate_row(raw, number, rows_path)
        if row["repo"] != REPO_SLUG:
            raise StudyError(f"row {number}: repository must be {REPO_SLUG}", path=rows_path)
        if row["pr"] in rows:
            raise StudyError(f"row {number}: duplicate PR {row['pr']}", path=rows_path)
        landings = {l.sha for l in frame.numbered if l.pr == row["pr"]}
        if landings and row["landing"] not in landings:
            raise StudyError(f"row {number}: landing {row['landing']} does not match the frame "
                             f"landing for PR {row['pr']}", path=rows_path)
        rows[row["pr"]] = row
    patch_status: dict[str, str] = {}
    for row in rows.values():
        locator = row["patch_locator"]
        if locator is None:
            continue
        entry = inventory.get(locator)
        if not isinstance(entry, dict) or set(entry) != {"path", "bytes", "sha256"}:
            patch_status[locator] = "not_inventoried"
            continue
        target = (base / entry["path"]).resolve()
        if base.resolve() not in target.parents or not target.is_file():
            patch_status[locator] = "inventory_path_unavailable"
            continue
        data = target.read_bytes()
        if len(data) != entry["bytes"] or sha256_bytes(data) != entry["sha256"]:
            patch_status[locator] = "inventory_mismatch"
            continue
        patch_status[locator] = "ok"
    digest = {
        "rows": inventory_entry(rows_path, "rows.jsonl"),
        "inventory": inventory_entry(inventory_path, "inventory.json"),
        "patches": {k: inventory[k] for k in sorted(inventory)},
    }
    return Archive(base, rows, inventory, digest, patch_status)


def in_window_rows(archive: Archive, frame: Frame) -> list[dict[str, Any]]:
    window_prs = {l.pr for l in frame.numbered}
    return [archive.rows[pr] for pr in sorted(archive.rows) if pr in window_prs]


def _patch_sections(data: bytes) -> dict[str, list[gitsrc.Hunk]]:
    sections: dict[str, list[gitsrc.Hunk]] = {}
    chunks = re.split(rb"(?m)^(?=diff --git )", data)
    for chunk in chunks:
        if not chunk.startswith(b"diff --git "):
            continue
        old = re.search(rb"(?m)^--- (?:a/(.*)|/dev/null)$", chunk)
        new = re.search(rb"(?m)^\+\+\+ (?:b/(.*)|/dev/null)$", chunk)
        if not old or not new:
            header = re.match(rb"diff --git a/(.*) b/(.*)$", chunk.split(b"\n", 1)[0])
            if not header:
                raise StudyError("unparseable patch section header")
            path = header.group(2).decode("utf-8")
        else:
            path_bytes = new.group(1) if new.group(1) is not None else old.group(1)
            if path_bytes is None:
                raise StudyError("patch section names no path")
            path = path_bytes.decode("utf-8")
        if path in sections:
            raise StudyError(f"patch names {path} twice")
        sections[path] = gitsrc.parse_hunks(chunk)
    return sections


def signed_lines(hunks: Sequence[gitsrc.Hunk]) -> list[tuple[str, bytes, bool]]:
    return [(l.sign, l.content, l.terminated) for h in hunks for l in h.lines if l.sign in "+-"]


def archive_check(repo: str, archive: Archive, row: Mapping[str, Any] | None, *, parent: str,
                  landing: str, path: str) -> dict[str, str]:
    if row is None or row["patch_locator"] is None:
        return {"state": "absent", "reason": "no archived PR-only patch"}
    locator = row["patch_locator"]
    status = archive.patch_status.get(locator)
    if status != "ok":
        return {"state": "patch_conflict", "reason": f"inventory:{status}"}
    data = (archive.root / archive.inventory[locator]["path"]).read_bytes()
    try:
        sections = _patch_sections(data)
    except (StudyError, UnicodeDecodeError) as exc:
        return {"state": "patch_conflict", "reason": f"unparseable:{exc}"}
    if path not in sections:
        return {"state": "patch_conflict", "reason": "selected file absent from patch"}
    landed = gitsrc.file_diff(repo, parent, landing, path, 0)
    if signed_lines(sections[path]) != signed_lines(landed):
        return {"state": "patch_conflict", "reason": "signed changed lines differ"}
    base_oid, head_oid = row["base_oid"], row["head_oid"]
    missing = [name for name, oid in (("base_oid", base_oid), ("head_oid", head_oid))
               if oid is None or not gitsrc.commit_exists(repo, oid)]
    if missing:
        return {"state": "changed_lines_only", "reason": "unavailable:" + ",".join(missing)}
    bases = gitsrc.merge_bases(repo, base_oid, head_oid)
    if not bases or len(bases) != 1:
        return {"state": "patch_conflict", "reason": "merge base ambiguous or unavailable"}

    def oid_at(commit: str) -> str | None:
        entry = gitsrc.tree_entry(repo, commit, path)
        return None if entry is None else entry.oid

    if (oid_at(bases[0]), oid_at(head_oid)) != (oid_at(parent), oid_at(landing)):
        return {"state": "patch_conflict", "reason": "tree/blob mismatch"}
    return {"state": "changed_lines_and_blobs", "reason": "signed lines and blobs agree"}


# ---------------------------------------------------------------------------
# Section 4.3 code filter
# ---------------------------------------------------------------------------


def suffix_of(path: str) -> str | None:
    base = path.rsplit("/", 1)[-1]
    for suffix in SUFFIXES:
        if base.endswith(suffix):
            return suffix
    lowered = base.lower()
    if any(lowered.endswith(s) for s in SUFFIXES):
        raise SpecGap("Section 4.3, Code filter: suffix case",
                      f"{path!r} carries a listed suffix only under case folding; the text makes "
                      "path matching case-insensitive for exclusions only")
    return None


def path_excluded(path: str) -> str | None:
    parts = path.split("/")
    for component in parts:
        if component.lower() in EXCLUDED_COMPONENTS:
            return f"excluded_component:{component}"
    if EXCLUDED_BASENAME.search(parts[-1]):
        return "excluded_basename"
    return None


def _blob_text_problem(data: bytes) -> str | None:
    if b"\0" in data:
        return "nul_byte"
    if b"\r" in data:
        return "carriage_return"
    try:
        data.decode("utf-8", errors="strict")
    except UnicodeDecodeError:
        return "invalid_utf8"
    return None


def _generated(data: bytes) -> bool:
    head = data.split(b"\n")[:10]
    text = b"\n".join(head).decode("utf-8", "replace").lower()
    return any(marker in text for marker in GENERATED_MARKERS)


def _strip_ascii_ws(data: bytes) -> bytes:
    return re.sub(rb"[ \t\n\x0b\x0c\r]", b"", data)


@dataclass
class FileSides:
    path: str
    old_oid: str | None
    new_oid: str | None
    old: bytes | None
    new: bytes | None


def code_filter(repo: str, change: gitsrc.RawChange, *, packet: bool) -> tuple[FileSides | None, str]:
    """Apply Section 4.3 to one changed path. Returns (sides, reason)."""
    path = change.path
    if suffix_of(path) is None:
        return None, "suffix"
    excluded = path_excluded(path)
    if excluded:
        return None, excluded
    old_present = change.old_oid != gitsrc.ZERO_OID
    new_present = change.new_oid != gitsrc.ZERO_OID
    for present, mode in ((old_present, change.old_mode), (new_present, change.new_mode)):
        if present and mode not in ACCEPTED_MODES:
            return None, f"mode:{mode}"
    old = gitsrc.read_blob(repo, change.old_oid) if old_present else None
    new = gitsrc.read_blob(repo, change.new_oid) if new_present else None
    for data in (old, new):
        if data is None:
            continue
        problem = _blob_text_problem(data)
        if problem:
            return None, problem
        if packet and data and not data.endswith(b"\n"):
            return None, "no_final_lf"
    flags = [_generated(d) for d in (old, new) if d is not None]
    if flags and any(flags) != all(flags):
        raise SpecGap("Section 4.3, Code filter: generated markers",
                      f"{path!r}: only one side carries a generated-file marker in its first ten "
                      "lines; the text does not say which side's content decides")
    if flags and all(flags):
        return None, "generated_marker"
    if _strip_ascii_ws(old or b"") == _strip_ascii_ws(new or b""):
        return None, "whitespace_only_delta"
    return FileSides(path, change.old_oid if old_present else None,
                     change.new_oid if new_present else None, old, new), "eligible"


def change_for(repo: str, parent: str, commit: str, path: str) -> gitsrc.RawChange | None:
    for change in gitsrc.changed_files(repo, parent, commit):
        if change.path == path:
            return change
    return None


# ---------------------------------------------------------------------------
# Section 4.4: nomination by blame
# ---------------------------------------------------------------------------


def _blank(content: bytes) -> bool:
    return _strip_ascii_ws(content) == b""


@dataclass
class FixMapping:
    fix: Landing
    denominator: int
    #: (intro_pr, path) -> mapped intro new-line numbers
    mapped: dict[tuple[int, str], list[int]] = field(default_factory=dict)
    eligible_paths: list[str] = field(default_factory=list)
    unmapped_reasons: dict[str, int] = field(default_factory=dict)
    #: (intro_pr, path) -> [(intro new line, fix old line)]: the private line join.
    joins: dict[tuple[int, str], list[tuple[int, int]]] = field(default_factory=dict)


def map_fix(repo: str, frame: Frame, fix: Landing,
            added_cache: dict[tuple[str, str], dict[int, bytes]]) -> FixMapping:
    parent = fix.parents[0]
    result = FixMapping(fix, 0)
    for change in gitsrc.changed_files(repo, parent, fix.sha):
        sides, reason = code_filter(repo, change, packet=False)
        if sides is None or sides.old is None:
            continue
        result.eligible_paths.append(change.path)
        hunks = gitsrc.file_diff(repo, parent, fix.sha, change.path, 0)
        deleted = [l for h in hunks for l in h.lines if l.sign == "-" and not _blank(l.content)]
        if not deleted:
            continue
        result.denominator += len(deleted)
        blamed = {b.final_line: b for b in gitsrc.blame(repo, parent, change.path)}
        for line in deleted:
            info = blamed.get(line.old_no)
            why = _map_line(repo, frame, fix, change.path, line, info, added_cache)
            if isinstance(why, tuple):
                result.mapped.setdefault(why, []).append(info.origin_line)
                result.joins.setdefault(why, []).append((info.origin_line, line.old_no))
            else:
                result.unmapped_reasons[why] = result.unmapped_reasons.get(why, 0) + 1
    return result


def _map_line(repo, frame, fix, path, line, info, added_cache):
    if info is None or info.content != line.content:
        return "blame_unavailable"
    if info.boundary:
        return "boundary_commit"
    origin = frame.by_sha.get(info.origin_sha)
    if origin is None or len(origin.parents) != 1 or origin.pr is None:
        return "origin_not_in_window_landing"
    if origin.order >= fix.order:
        return "origin_not_earlier"
    if info.origin_path != path:
        return "path_changed"
    key = (origin.sha, path)
    if key not in added_cache:
        hunks = gitsrc.file_diff(repo, origin.parents[0], origin.sha, path, 0)
        added_cache[key] = {l.new_no: l.content for h in hunks for l in h.lines if l.sign == "+"}
    if added_cache[key].get(info.origin_line) != info.content:
        return "no_matching_added_line"
    _refuse_ambiguous_mapping(repo, origin, path, info, added_cache)
    return (origin.pr, path)


def _refuse_ambiguous_mapping(repo, origin, path, info, cache) -> None:
    """Section 4.4: "Exclude ambiguous mappings", a term the text does not define.

    A mapping that meets the exact path, line-number and line-byte rules is
    one-to-one by construction (blame gives each final line one origin line).
    It can still be called ambiguous when the matched bytes occur on more than
    one line of the introducing landing's version of the file: the bytes alone
    then name several introducing lines, and blame's alignment picks one. The
    text does not say whether the exact line number resolves that, so the
    runner refuses rather than keep or exclude the mapping.
    """
    key = ("blob", origin.sha, path)
    if key not in cache:
        entry = gitsrc.tree_entry(repo, origin.sha, path)
        data = gitsrc.read_blob(repo, entry.oid) if entry is not None else b""
        counts: dict[bytes, int] = {}
        for content in data.split(b"\n")[:-1] if data.endswith(b"\n") else data.split(b"\n"):
            counts[content] = counts.get(content, 0) + 1
        cache[key] = counts
    if cache[key].get(info.content, 0) > 1:
        raise SpecGap("Section 4.4, Nomination: ambiguous mappings",
                      f"a deleted fixing line of {path!r} blames to line {info.origin_line} of PR "
                      f"#{origin.pr}, whose version of the file holds those exact bytes on "
                      f"{cache[key][info.content]} lines; the text excludes 'ambiguous mappings' "
                      "without defining them")


# ---------------------------------------------------------------------------
# Screening a pair
# ---------------------------------------------------------------------------


@dataclass
class PairResult:
    row: dict[str, Any]
    candidate: dict[str, Any] | None = None
    files: dict[str, bytes] = field(default_factory=dict)
    #: Private source metadata: absent archive fields, detector evidence.
    metadata: dict[str, Any] = field(default_factory=dict)


def _base_row(intro_pr: int | None, fix: Landing) -> dict[str, Any]:
    return {
        "intro_pr": intro_pr, "fix_pr": fix.pr,
        "artifact_id": artifact_id(intro_pr, fix.pr) if intro_pr is not None else None,
        "intro_oid": None, "fix_oid": fix.sha, "author": None, "attribution_basis": [],
        "detector_family": "unknown", "detector_basis": "", "patch_checks": {
            "intro": {"state": "not_reached", "reason": "not reached"},
            "fix": {"state": "not_reached", "reason": "not reached"}},
        "tier": None, "mapped": 0, "denominator": 0, "file": None, "size_bucket": None,
        "rank": None, "stage": "", "reason": "", "source_inventory": {}, "packet_sha256": None,
        "key_call_ids": [], "accepted": False, "enrolled": False,
    }


ARCHIVE_NULLABLE = ("title", "body", "head_branch", "head_oid", "base_oid", "patch_locator")


def absent_fields(row: Mapping[str, Any] | None, landing: Landing | None) -> list[str]:
    """Section 4.2: record absent fields. Null archive fields, or the whole row."""
    absent = ["archive_row"] if row is None else [name for name in ARCHIVE_NULLABLE if row[name] is None]
    if landing is not None and not sources.message_body(landing.message).strip():
        absent.append("landed_body")
    return absent


def source_metadata(archive: Archive, fix: Landing, intro_pr: int | None, frame: Frame) -> dict[str, Any]:
    """The private record of a ledger row's sources (Section 4.2 and the historical detector)."""
    fix_row = archive.rows.get(fix.pr)
    detector = sources.detector_record(fix_pr_body=None if fix_row is None else fix_row["body"],
                                       landed_message=fix.message)
    intro = frame.units.get(intro_pr) if intro_pr is not None else None
    return {
        "fix_pr": fix.pr, "intro_pr": intro_pr,
        "absent": {"fix": absent_fields(fix_row, fix),
                   "intro": None if intro_pr is None else absent_fields(archive.rows.get(intro_pr), intro)},
        "detector": detector,
    }


def screen_pair(repo: str, frame: Frame, archive: Archive, matcher: Matcher, intro_pr: int,
                mapping: FixMapping, cited: bool) -> PairResult:
    """Screen one nominated pair. The recorded stage and reason are those of the first
    failed step in the registered numbering of Section 4: 1 source unit, 2 primary
    metadata, 3 code filter (the selected file's introducing and fixing blobs), 5
    priority, 6 author stratum, 7 packet (archive check, rendering, identity, caps and
    the key dossier). Step 4 (nomination) produced the pair."""
    fix = mapping.fix
    row = _base_row(intro_pr, fix)
    row["denominator"] = mapping.denominator
    fix_row = archive.rows.get(fix.pr)
    metadata = source_metadata(archive, fix, intro_pr, frame)
    detector = metadata["detector"]
    row["detector_family"], row["detector_basis"] = detector["family"], detector["basis"]
    per_file = {path: sorted(lines) for (pr, path), lines in mapping.mapped.items() if pr == intro_pr}
    b = sum(len(v) for v in per_file.values())
    row["mapped"] = b

    def fail(stage: str, reason: str) -> PairResult:
        row["stage"], row["reason"] = stage, reason
        return PairResult(row, metadata=metadata)

    # Section 4.1: source unit
    refuse_ambiguous_unit(frame, intro_pr)
    if intro_pr in frame.excluded:
        return fail("source_unit", frame.excluded[intro_pr])
    intro = frame.units.get(intro_pr)
    if intro is None:
        return fail("source_unit", "intro_not_in_window_landing")
    if intro.order >= fix.order:
        return fail("source_unit", "intro_not_earlier")
    row["intro_oid"] = intro.sha

    # Section 4.2: primary metadata
    description = sources.fix_description(
        archive_title=None if fix_row is None else fix_row["title"],
        archive_body=None if fix_row is None else fix_row["body"],
        has_row=fix_row is not None, landed_message=fix.message)
    metadata["description_source"] = description.source
    if not description.has_primary_evidence:
        metadata["absent"]["fix"].append("fix_description")
        return fail("primary_metadata", "no_primary_repair_evidence")

    # Section 4.3: code filter on the file Section 4.7 selects (largest b, then
    # ascending UTF-8 path bytes). Without a mapped line there is no such file and
    # Section 4.5 (which needs b >= 1 for either tier) decides the pair.
    path = None
    intro_sides = fix_sides = None
    if per_file:
        path = sorted(per_file, key=lambda p: (-len(per_file[p]), p.encode("utf-8")))[0]
        row["file"] = path
        intro_change = change_for(repo, intro.parents[0], intro.sha, path)
        fix_change = change_for(repo, fix.parents[0], fix.sha, path)
        if intro_change is None or fix_change is None:
            return fail("code_filter", "selected_file_change_missing")
        intro_sides, why = code_filter(repo, intro_change, packet=True)
        if intro_sides is None:
            return fail("code_filter", f"intro:{why}")
        fix_sides, why = code_filter(repo, fix_change, packet=False)
        if fix_sides is None:
            return fail("code_filter", f"fix:{why}")

    # Section 4.5: priority
    d = mapping.denominator
    tier = 1 if (b >= 1 and cited) else 2 if ((2 * b >= d and b >= 2) or (b == d == 1)) else None
    row["tier"] = tier
    if tier is None:
        return fail("priority", "no_tier")

    # Section 4.6: author stratum
    intro_row = archive.rows.get(intro_pr)
    attribution = sources.author_stratum(
        archived_body=None if intro_row is None else intro_row["body"], subject=intro.subject,
        landing_message=intro.message,
        archive_trailers=[] if intro_row is None else intro_row["commit_trailers"],
        head_branch=None if intro_row is None else intro_row["head_branch"])
    row["attribution_basis"] = attribution.basis
    if attribution.family is None:
        return fail("author_stratum", attribution.reason)
    row["author"] = attribution.family
    assert path is not None and intro_sides is not None and fix_sides is not None

    # Section 4.7: packet. The archive check, separately for the introducing and fixing PR.
    checks = {
        "intro": archive_check(repo, archive, intro_row, parent=intro.parents[0], landing=intro.sha,
                               path=path),
        "fix": archive_check(repo, archive, fix_row, parent=fix.parents[0], landing=fix.sha, path=path),
    }
    row["patch_checks"] = checks
    if any(c["state"] == "patch_conflict" for c in checks.values()):
        return fail("archive_check", "patch_conflict")

    suffix = suffix_of(path)
    intro_hunks = gitsrc.file_diff(repo, intro.parents[0], intro.sha, path, CONTEXT_LINES)
    rendered = mat.render_hunks(suffix, intro_hunks)
    bucket = mat.size_bucket(rendered.displayed_changes)
    row["size_bucket"] = bucket
    if matcher.has_match(rendered.text):
        return fail("packet", "identity_match")
    review_bytes = reviewer_message(rendered.text).encode("utf-8")
    if len(review_bytes) > REVIEWER_MESSAGE_CAP:
        return fail("packet", "reviewer_message_over_cap")
    if mat.judge_message_bound_bytes(rendered.text, "") > JUDGE_MESSAGE_CAP:
        return fail("packet", "judge_message_over_cap")

    for data in (fix_sides.old, fix_sides.new):
        if data and not data.endswith(b"\n"):
            raise SpecGap("Section 4.3 / Section 5 REPAIR: final LF",
                          f"a fix blob of {path!r} lacks a final LF; the text requires a final LF "
                          "for blobs used in packets and does not say whether the dossier is one")
    fix_hunks = gitsrc.file_diff(repo, fix.parents[0], fix.sha, path, CONTEXT_LINES)
    repair = mat.render_hunks(suffix, fix_hunks, "P", "Q")
    new_file = intro_sides.old is None
    tests = test_hunks(repo, intro, fix, path)
    dossier = mat.build_dossier(rendered, per_file[path], new_file, repair, description.lines, tests)
    if dossier is None:
        return fail("dossier", "mandatory_dossier_over_key_cap")

    row["stage"], row["reason"] = "screened", "eligible"
    row["packet_sha256"] = sha256_bytes(review_bytes)
    intro_add, intro_del = gitsrc.numstat(repo, intro.parents[0], intro.sha)
    candidate = {
        "artifact_id": row["artifact_id"], "intro_pr": intro_pr, "fix_pr": fix.pr,
        "author": attribution.family, "tier": tier, "size_bucket": bucket, "file": path,
        "suffix": suffix, "new_file": new_file, "mapped_lines": per_file[path],
        "mapped_anchors": dossier.mapped, "detector_family": detector["family"],
        "description_source": description.source,
        "test_excerpt_truncated": dossier.test_excerpt_truncated,
        "sizes": {
            "displayed_additions": rendered.additions, "displayed_deletions": rendered.deletions,
            "old_lines": None if intro_sides.old is None else intro_sides.old.count(b"\n"),
            "new_lines": None if intro_sides.new is None else intro_sides.new.count(b"\n"),
            "old_bytes": None if intro_sides.old is None else len(intro_sides.old),
            "new_bytes": None if intro_sides.new is None else len(intro_sides.new),
            "pr_additions": intro_add, "pr_deletions": intro_del,
        },
        "sources": {
            "intro_commit": intro.sha, "intro_parent": intro.parents[0], "fix_commit": fix.sha,
            "fix_parent": fix.parents[0], "path": path,
            "intro_old_blob": intro_sides.old_oid, "intro_new_blob": intro_sides.new_oid,
            "fix_old_blob": fix_sides.old_oid, "fix_new_blob": fix_sides.new_oid,
        },
        "anchors": sorted(rendered.anchors),
    }
    joins = source_joins(path, intro_sides, fix_sides, rendered, repair, new_file, description,
                         fix.pr, dossier, mapping.joins.get((intro_pr, path), []))
    files = {
        "material.txt": rendered.text.encode("utf-8"),
        "reviewer-message.txt": review_bytes,
        "dossier.txt": dossier.text.encode("utf-8"),
        "dossier-sections.json": (J({
            "material_anchors": rendered.anchors, "mapped": dossier.mapped, "new_file": new_file,
            "repair_anchors": repair.anchors, "description": dossier.description,
            "tests": dossier.tests, "test_excerpt_truncated": dossier.test_excerpt_truncated,
        }) + "\n").encode("utf-8"),
        "joins.json": (J(joins) + "\n").encode("utf-8"),
    }
    row["source_inventory"] = {
        name: {"path": f"candidates/{row['artifact_id']}/{name}", "bytes": len(data),
               "sha256": sha256_bytes(data)}
        for name, data in sorted(files.items()) if name not in ("dossier-sections.json", "joins.json")}
    return PairResult(row, candidate, files, metadata)


def _side_join(prefix_letter: str, anchor: str, path: str, old_blob: str | None,
               new_blob: str | None) -> dict[str, Any]:
    old_letter = prefix_letter
    side = "old" if anchor[0] == old_letter else "new"
    return {"path": path, "side": side, "blob": old_blob if side == "old" else new_blob,
            "line": int(anchor[1:])}


def source_joins(path: str, intro_sides: FileSides, fix_sides: FileSides, rendered: mat.Rendered,
                 repair: mat.Rendered, new_file: bool, description: sources.Description, fix_pr: int,
                 dossier: mat.Dossier, line_joins: Sequence[tuple[int, int]]) -> dict[str, Any]:
    """Section 12: source-blob, path, side and line joins for every dossier reference.

    These original locators stay private; the reviewer material, dossier and card
    carry only generated anchors.
    """
    refs: dict[str, Any] = {}
    for anchor in rendered.anchors:
        refs[anchor] = {"source": "intro", **_side_join("O", anchor, path, intro_sides.old_oid,
                                                         intro_sides.new_oid)}
    if new_file:
        refs["O0"] = {"source": "intro", "path": path, "side": "old", "blob": None, "line": 0,
                      "absent": True}
    for anchor in repair.anchors:
        refs[anchor] = {"source": "fix", **_side_join("P", anchor, path, fix_sides.old_oid,
                                                       fix_sides.new_oid)}
    for number, (field_name, line) in enumerate(description.locators, start=1):
        refs[f"D{number}"] = {"source": field_name, "pr": fix_pr, "line": line}
    for number, locator in enumerate(dossier.test_locators, start=1):
        refs[f"T{number}"] = {"source": "fix_test", **locator}
    return {"refs": refs,
            "mapped_lines": [{"intro_new_line": a, "fix_old_line": b} for a, b in sorted(line_joins)]}


# ---------------------------------------------------------------------------
# Section 5: test excerpt
# ---------------------------------------------------------------------------


def _test_status(path: str) -> tuple[bool, bool]:
    """(clear test file, matches only through the broader Section 4 lists)."""
    suffix = suffix_of(path)
    if suffix is None:
        return False, False
    parts = path.split("/")
    base = parts[-1]
    clear = any(c.lower() in TEST_COMPONENTS for c in parts[:-1]) or bool(TEST_BASENAME.search(base))
    broad = any(c.lower() in EXCLUDED_COMPONENTS for c in parts[:-1]) or bool(EXCLUDED_BASENAME.search(base))
    return clear, (broad and not clear)


def _hunk_lines(hunk: gitsrc.Hunk) -> list[bytes]:
    return [l.sign.encode() + l.content for l in hunk.lines]


def _contains_token(hunk: gitsrc.Hunk, tokens: set[bytes]) -> bool:
    """Token reading: a changed line carries the token as one of its own identifiers."""
    changed = [l.content for l in hunk.lines if l.sign in "+-"]
    return bool(sources.identifiers(changed) & tokens)


def _contains_substring(hunk: gitsrc.Hunk, tokens: set[bytes]) -> bool:
    """Substring reading: a changed line contains the token's exact bytes anywhere."""
    changed = [l.content for l in hunk.lines if l.sign in "+-"]
    return any(token in content for content in changed for token in tokens)


def test_hunks(repo: str, intro: Landing, fix: Landing, path: str) -> list[mat.TestHunk]:
    file_hunks = gitsrc.file_diff(repo, intro.parents[0], intro.sha, path, 0)
    file_tokens = sources.identifiers(l.content for h in file_hunks for l in h.lines if l.sign in "+-")
    pr_tokens: set[bytes] = set()
    for change in gitsrc.changed_files(repo, intro.parents[0], intro.sha):
        try:
            hunks = gitsrc.file_diff(repo, intro.parents[0], intro.sha, change.path, 0)
        except StudyError:
            continue
        pr_tokens |= sources.identifiers(l.content for h in hunks for l in h.lines if l.sign in "+-")
    chosen: list[tuple[bytes, int, int, gitsrc.Hunk, str]] = []
    for change in gitsrc.changed_files(repo, fix.parents[0], fix.sha):
        clear, broad_only = _test_status(change.path)
        if not clear and not broad_only:
            continue
        try:
            hunks = gitsrc.file_diff(repo, fix.parents[0], fix.sha, change.path, TEST_CONTEXT_LINES)
        except StudyError:
            if clear:
                raise SpecGap("Section 5, Test excerpt", f"test file {change.path!r} is binary")
            continue
        for hunk in hunks:
            in_file = _contains_token(hunk, file_tokens)
            in_pr = _contains_token(hunk, pr_tokens)
            if in_file != in_pr:
                raise SpecGap("Section 5, Test excerpt: introducing lines",
                              f"a test hunk of {change.path!r} matches identifiers from the whole "
                              "introducing PR but not from the selected file (or the reverse); the "
                              "text does not say which introducing lines supply identifiers")
            if in_file != _contains_substring(hunk, file_tokens) or \
                    in_pr != _contains_substring(hunk, pr_tokens):
                raise SpecGap("Section 5, Test excerpt: exact token",
                              f"a changed line of a test hunk of {change.path!r} contains an "
                              "introducing identifier only inside a longer identifier; the text "
                              "says 'containing an exact such token' without saying whether the "
                              "token must stand alone")
            if not in_file:
                continue
            if broad_only:
                raise SpecGap("Section 5, Test excerpt: test file predicates",
                              f"{change.path!r} is a test file only through Section 4's broader "
                              "exclusion lists (fixtures, snapshots, vendor, build, .min, ...); the "
                              "text does not say which predicates identify test files")
            chosen.append((change.path.encode("utf-8"), hunk.old_start, hunk.new_start, hunk,
                           change))
    chosen.sort(key=lambda item: item[:3])
    result = []
    for _, old_start, new_start, hunk, test_change in chosen:
        test_path = test_change.path
        lines = []
        for line in hunk.lines:
            if not line.terminated:
                raise SpecGap("Section 12 TESTS", f"a test hunk of {test_path!r} ends without a final "
                              "LF; rendering of the no-newline marker is unspecified")
            try:
                text = (line.sign.encode() + line.content).decode("utf-8")
            except UnicodeDecodeError:
                raise SpecGap("Section 12 TESTS", f"test file {test_path!r} is not valid UTF-8")
            if "\r" in text or "\0" in text:
                raise SpecGap("Section 12 TESTS", f"test file {test_path!r} contains CR or NUL")
            lines.append(text)
        zero = gitsrc.ZERO_OID
        result.append(mat.TestHunk(
            test_path, old_start, new_start, lines, [(l.old_no, l.new_no) for l in hunk.lines],
            None if test_change.old_oid == zero else test_change.old_oid,
            None if test_change.new_oid == zero else test_change.new_oid))
    return result


# ---------------------------------------------------------------------------
# Citations
# ---------------------------------------------------------------------------


def fix_citations(repo: str, frame: Frame, archive: Archive, fix: Landing) -> set[int]:
    candidates = {pr for pr, landing in frame.units.items() if landing.order < fix.order}
    candidates |= {pr for pr in frame.excluded}
    row = archive.rows.get(fix.pr)
    texts = [fix.subject, fix.message]
    if row is not None:
        texts += [row["title"] or "", row["body"] or ""]
    cited: set[int] = set()
    for text in texts:
        cited |= sources.local_citations(text, fix_pr=fix.pr, candidate_prs=candidates)
    defect_texts = [fix.message] + ([row["body"]] if row is not None and row["body"] else [])
    readings: dict[tuple[str, str], set[int]] = {}
    for reading in ("last_standalone", "every_line", "every_line_folded"):
        values = [v for text in defect_texts for v in sources.defect_in_readings(text)[reading]]
        for case, extract in (("lowercase", sources.hex_prefixes), ("folded", sources.hex_prefixes_folded)):
            prs = set()
            for prefix in sorted({p for v in values for p in extract(v)}):
                found = gitsrc.disambiguate(repo, prefix)
                landing = frame.by_sha.get(found[0]) if len(found) == 1 else None
                if landing is not None and landing.pr is not None and landing.pr != fix.pr:
                    prs.add(landing.pr)
            readings[(reading, case)] = prs
    if len({frozenset(v) for v in readings.values()}) > 1:
        detail = "; ".join(f"{r}/{c}: {sorted(v)}" for (r, c), v in sorted(readings.items()))
        raise SpecGap("Section 4.5, Priority: Defect-in SHA prefix",
                      f"fix PR {fix.pr}: the Defect-in readings (the pinned parser's last standalone "
                      "value or every Defect-in line; lowercase or case-folded hex digits) cite "
                      f"different introductions: {detail}")
    cited |= readings[("last_standalone", "lowercase")]
    cited.discard(fix.pr)
    return cited


# ---------------------------------------------------------------------------
# Selection lists (Section 4.8)
# ---------------------------------------------------------------------------


def selection_lists(candidates: Sequence[Mapping[str, Any]]) -> dict[str, list[str]]:
    """Per author family: Tier 1 alternating small/large, then Tier 2 likewise."""
    result: dict[str, list[str]] = {}
    for family in FAMILIES:
        sequence: list[str] = []
        for tier in (1, 2):
            lists = {}
            for bucket in ("1-40", "41+"):
                items = [c for c in candidates
                         if c["author"] == family and c["tier"] == tier and c["size_bucket"] == bucket]
                items.sort(key=lambda c: h_sort_key("candidate", c["intro_pr"], c["fix_pr"]))
                lists[bucket] = [c["artifact_id"] for c in items]
            small, large = lists["1-40"], lists["41+"]
            i = j = 0
            take_small = True
            while i < len(small) or j < len(large):
                if (take_small and i < len(small)) or j >= len(large):
                    sequence.append(small[i])
                    i += 1
                else:
                    sequence.append(large[j])
                    j += 1
                take_small = not take_small
        result[family] = sequence
    return result


# ---------------------------------------------------------------------------
# The screen command
# ---------------------------------------------------------------------------


SCREEN_CONFIG_KEYS = ("pins", "host_ids")


def screening_config(config: Mapping[str, Any]) -> dict[str, Any]:
    pins = config.get("pins")
    if pins != PINS:
        raise StudyError(f"config pins must equal the registered pins {PINS}")
    host_ids = config.get("host_ids", [])
    if not isinstance(host_ids, list) or not all(isinstance(h, str) for h in host_ids):
        raise StudyError("config host_ids must be an array of bare strings")
    return {"pins": dict(pins), "host_ids": list(host_ids)}


PINNED_PARSER_RELPATH = "scripts/dev/check_detection_record.py"
#: The registered snapshot of the pinned repository (Section 4), independent of the
#: snapshot a fixture screens.
PINNED_SNAPSHOT = SNAPSHOT


def check_pinned_parser(runner_repo: Path = REPO_ROOT) -> dict[str, Any]:
    """Section 4: run "the pinned repository's ``detection_fields`` parser".

    The runner imports the parser from its own checkout; it must be byte-identical
    to the parser at the registered snapshot of the pinned repository.
    """
    path = runner_repo / PINNED_PARSER_RELPATH
    current = path.read_bytes()
    pinned = gitsrc.git(str(runner_repo), "show", f"{PINNED_SNAPSHOT}:{PINNED_PARSER_RELPATH}")
    if current != pinned:
        raise StudyError(f"detection_fields parser differs from the pinned copy at {PINNED_SNAPSHOT}",
                         path=path)
    return {"path": PINNED_PARSER_RELPATH, "snapshot": PINNED_SNAPSHOT, "bytes": len(current),
            "sha256": sha256_bytes(current)}


def screen(*, repo: str, archive_dir: str, config: Mapping[str, Any], private: Path,
           snapshot: str = SNAPSHOT) -> dict[str, Any]:
    gitsrc.check_repo_config(repo)
    parser = check_pinned_parser()
    frame = enumerate_frame(repo, snapshot)
    archive = load_archive(archive_dir, frame)
    frozen_config = screening_config(config)
    inputs = private_subdir(private, "inputs")
    frame_ids = [{"sha": l.sha, "parents": l.parents, "pr": l.pr, "committer_epoch": l.epoch}
                 for l in frame.in_window]
    window_rows = in_window_rows(archive, frame)
    sha_inventory, sha_ambiguous = sha_inventory_readings(frame.certain_units(), frame.numbered_any)
    matcher_doc = expand_matcher(
        author_emails=[e for r in window_rows for e in r["author_emails"]],
        author_logins=[x for r in window_rows for x in r["author_logins"]],
        host_ids=frozen_config["host_ids"],
        sha_inventory=sha_inventory, sha_ambiguous=sha_ambiguous)
    write_json_file(inputs / "screen-config.json", frozen_config)
    write_json_file(inputs / "frame-ids.json", {"snapshot": snapshot, "landings": frame_ids})
    write_json_file(inputs / "archive-digest.json", archive.digest)
    write_json_file(inputs / "matcher-v0.json", matcher_doc)
    matcher = Matcher(matcher_doc)

    ledger: list[dict[str, Any]] = []
    metadata_rows: list[dict[str, Any]] = []
    candidates: list[dict[str, Any]] = []
    pending: list[PairResult] = []
    added_cache: dict[Any, Any] = {}
    fixes = [l for l in frame.units.values() if sources.is_fix_subject(l.subject)]
    fixes.sort(key=lambda l: l.order)
    for fix in fixes:
        refuse_ambiguous_unit(frame, fix.pr)
        mapping = map_fix(repo, frame, fix, added_cache)
        cited = fix_citations(repo, frame, archive, fix)
        blamed = {pr for (pr, _path) in mapping.mapped}
        nominated = sorted(blamed | cited)
        if not nominated:
            row = _base_row(None, fix)
            row["denominator"] = mapping.denominator
            metadata = source_metadata(archive, fix, None, frame)
            row["detector_family"] = metadata["detector"]["family"]
            row["detector_basis"] = metadata["detector"]["basis"]
            row["stage"] = "nomination"
            row["reason"] = "insertion_only_repair" if mapping.denominator == 0 else "no_nomination"
            ledger.append(row)
            metadata_rows.append(metadata)
            continue
        for intro_pr in nominated:
            result = screen_pair(repo, frame, archive, matcher, intro_pr, mapping, intro_pr in cited)
            ledger.append(result.row)
            metadata_rows.append(result.metadata)
            if result.candidate is not None:
                candidates.append(result.candidate)
                pending.append(result)
    check_id_collisions(id_derivations(
        [(r["intro_pr"], r["fix_pr"]) for r in ledger if r["intro_pr"] is not None],
        [(c["intro_pr"], c["fix_pr"]) for c in candidates]), path=inputs)
    for result in pending:
        directory = private_subdir(private, "candidates", result.candidate["artifact_id"])
        for name, data in result.files.items():
            (directory / name).write_bytes(data)
        write_json_file(directory / "candidate.json", result.candidate)
    lists = selection_lists(candidates)
    positions = {aid: rank for fam in lists for rank, aid in enumerate(lists[fam], start=1)}
    for row in ledger:
        if row["artifact_id"] in positions and row["stage"] == "screened":
            row["rank"] = positions[row["artifact_id"]]
    write_jsonl_file(inputs / "frame-v0.jsonl", ledger)
    write_jsonl_file(inputs / "source-metadata-v0.jsonl", metadata_rows)
    write_json_file(inputs / "selection-v0.json", {"order": list(VISIT_ORDER), "lists": lists})
    manifest = {
        "snapshot": snapshot,
        "frame_ids_sha256": inventory_entry(inputs / "frame-ids.json", "inputs/frame-ids.json"),
        "matcher": inventory_entry(inputs / "matcher-v0.json", "inputs/matcher-v0.json"),
        "matcher_sha256": matcher_sha256(matcher_doc),
        "archive": inventory_entry(inputs / "archive-digest.json", "inputs/archive-digest.json"),
        "screen_config": inventory_entry(inputs / "screen-config.json", "inputs/screen-config.json"),
        "frame": inventory_entry(inputs / "frame-v0.jsonl", "inputs/frame-v0.jsonl"),
        "source_metadata": inventory_entry(inputs / "source-metadata-v0.jsonl",
                                           "inputs/source-metadata-v0.jsonl"),
        "selection": inventory_entry(inputs / "selection-v0.json", "inputs/selection-v0.json"),
        "detection_parser": parser,
        "counts": {"in_window": len(frame.in_window), "numbered": len(frame.numbered),
                   "source_units": len(frame.units), "fixes": len(fixes),
                   "ledger_rows": len(ledger), "candidates": len(candidates)},
    }
    write_json_file(inputs / "screen-manifest.json", manifest)
    return manifest
