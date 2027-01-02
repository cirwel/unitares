#!/usr/bin/env python3
"""Check documentation health: dead refs, ghost tools, hardcoded IPs/counts.

Can also print an advisory **demotion-candidate** list: planning/RFC docs whose
own status says the work shipped but which still live in an active location
(proposals/ outside resolved/, or the ontology/ identity tree). That list is
triage, not a defect, so it is opt-in via ``--demotion-candidates`` and never
affects the exit code; clear it by moving fully-shipped docs to
proposals/resolved/ (or stubbing them out) on a real signal, rather than letting
a subsystem's doc set sprawl.

Usage:
    python3 scripts/diagnostics/check_doc_health.py [--strict] [--demotion-candidates]

Exit codes:
    0 — no warnings (or warnings only in non-strict mode)
    1 — warnings found (strict mode only) — demotion candidates excluded
"""

import builtins
import json
import os
import re
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]

# Directories to skip when scanning .md files.
# `.worktrees` lives inside the parent checkout but belongs to parallel branches;
# auditing it double-counts every other worktree's in-flight docs as "dead refs"
# against the current branch's tree.
SKIP_DIRS = {
    ".git",
    ".venv",
    "venv",
    ".pytest_cache",
    "node_modules",
    ".claude",
    "archive",
    "__pycache__",
    ".hypothesis",
    ".agent-guides",
    "plans",
    "superpowers",
    ".worktrees",
    ".review-cache",
    "deps",
    "_build",
}


def _skip_scan_dir(path: Path) -> bool:
    # The proposal archive is a canonical reading path, with maintained links
    # and index coverage. Other historical archive trees remain out of scope.
    proposal_archive = REPO_ROOT / "docs" / "proposals" / "archive"
    return path.name in SKIP_DIRS and path != proposal_archive


# Files to skip (historical records — dead refs are expected)
SKIP_FILES = {"docs/CHANGELOG.md", "CHANGELOG.md"}

# Changelog fragments are CHANGELOG.md content awaiting the release cut, which
# folds them in and deletes them, so they are skipped for the same reason. Each
# would otherwise also read as an index orphan: nothing links a fragment.
SKIP_DIRS_EXACT = {Path("docs") / "changelog.d"}

# --- Check 1: Dead file references ---

# Patterns that look like file paths in docs
_PATH_PATTERNS = [
    # Backtick-quoted paths: `src/foo.py`, `config/bar.py`
    re.compile(r"`((?:src|config|scripts|docs|db|dashboard)/[^`\s]+)`"),
    # Markdown links: [text](path/to/file)
    re.compile(r"\]\(((?:src|config|scripts|docs|db|dashboard)/[^\)#\s]+)\)"),
]

# Individual files where dead refs are expected. Keep these narrow: most
# ontology docs are current contract docs, but the dated plan is an intentionally
# preserved internal ledger after public master removed some private drafts.
_DEAD_REF_SKIP_FILES = {"docs/ontology/plan-2026-06-14.md"}

# Directories where dead refs are expected: historical planning records, not
# current documentation. Specs/handoffs/plans describe intent at a moment in
# time; implementation often lands under different names, so refs drift by
# design. Keep these files auditable for hardcoded IPs/counts (which DO need
# to stay current) but skip the dead-ref check.
# `proposals` is added because design proposals reference paths the proposal
# would create. When a proposal lands the refs become real; when it stalls or
# changes scope they look "dead" but the doc is correctly capturing what was
# planned at proposal time. Same reasoning as `specs`/`handoffs`/`plans`.
_DEAD_REF_SKIP_DIRS = {"specs", "handoffs", "plans", "proposals"}

# Relative-link checking uses a NARROWER exemption. The rationale above is
# about *bare filename* refs to implementation that landed under another name
# or never landed at all -- measured 2026-08-16, including `proposals` in
# check_dead_refs surfaces 23 such refs. They are NOT one clean class: some are
# genuine drift (a placeholder migration slot `0NN_identities_shadow.sql`, a
# planned-but-unbuilt `wave3-capture-goldens.sh`), others are app-relative
# shorthand for files that DO exist but not at that path from the repo root
# (`scripts/live_smoke.exs` lives under elixir/agent_orchestrator/). Either way
# they are noise against a bare-ref check, which is why the exemption stays.
#
# A broken `[text](path.md)` link is a different animal: the target is a doc in
# this repo, the link is clickable, and it is broken for a reader today. That
# is not drift-by-design. `docs/proposals/` in particular is NOT purely
# historical -- it holds the live RFC thread, and moving a record into
# `resolved/` is exactly the operation that breaks sibling links. Including it
# costs one pre-existing finding and zero noise (measured same day: 1 warning).
_REL_LINK_SKIP_DIRS = {"specs", "handoffs", "plans"}


_REVIEW_SUFFIXES = (
    ".code-review.md",
    ".dialectic-review.md",
    ".adversary-review.md",
)


def _strip_ref_locator(ref: str) -> str:
    """Return the bare filesystem path from a doc reference.

    Doc refs commonly carry locators after the path:
        src/foo.py:73                  — line number
        src/foo.py:73-99               — ASCII range
        src/foo.py:73–99               — en-dash range (markdown editors auto-correct)
        src/foo.py:73,99               — comma-separated line list
        src/foo.py:func_name           — symbol reference
        src/foo.py::js_func(           — JS double-colon function
        src/foo.py::PROPERTY           — same, capitalized

    Filesystem paths cannot contain `:` on POSIX (Windows drive letters
    don't apply here — the path-pattern regex requires the path to start
    with one of {src,config,scripts,docs,db,dashboard}/, which excludes
    Windows-style refs). So splitting on the first `:` is sufficient.
    """
    return ref.split(":", 1)[0]


def check_dead_refs(md_files: list[Path]) -> list[str]:
    warnings = []
    seen = set()
    for fpath in md_files:
        rel = fpath.relative_to(REPO_ROOT)
        if rel.as_posix() in _DEAD_REF_SKIP_FILES:
            continue
        if any(d in rel.parts for d in _DEAD_REF_SKIP_DIRS):
            continue
        # Review artifacts (code-review, dialectic-review, adversary-review)
        # capture point-in-time references during a review pass; the code
        # they cite legitimately moves on after the review lands. Treat them
        # the same as plans/specs/handoffs — auditable for hardcoded IPs/
        # counts (which DO need to stay current) but skip the dead-ref check.
        if rel.name.endswith(_REVIEW_SUFFIXES):
            continue
        for i, line in enumerate(fpath.read_text(errors="replace").splitlines(), 1):
            for pat in _PATH_PATTERNS:
                for match in pat.finditer(line):
                    ref = match.group(1).rstrip(".,;:)")
                    ref_path = _strip_ref_locator(ref)
                    if ref_path in seen:
                        continue
                    seen.add(ref_path)
                    # Refs INTO docs/handoffs/ are operator-local by
                    # convention: the directory is gitignored and holds
                    # private handoffs; public docs cite them by filename
                    # as provenance (see e.g. AGENTS.md strict-identity
                    # stage-1 burn-in, wave-3 §5.2 audit summary). They
                    # are expected to be unresolvable in the public tree.
                    if ref_path.startswith("docs/handoffs/"):
                        continue
                    # Skip wildcards, placeholders, and example paths
                    if any(c in ref_path for c in "*<>{}"):
                        continue
                    if "/foo" in ref_path or "YYYY" in ref_path:
                        continue
                    # Check if file or directory exists
                    candidate = REPO_ROOT / ref_path
                    if not candidate.exists():
                        warnings.append(f"  {rel}:{i}: dead ref `{ref}`")
    return warnings


# --- Check 1a: References to files that have moved or been deleted ---
#
# check_dead_refs exempts proposals (and plans/specs/handoffs) because a design
# document names files it would create, and it only matches six path prefixes.
# That exemption also hid the commonest kind of staleness in living documents:
# a pointer to a file that existed when the document was written and has since
# been moved or deleted. Git can tell the two apart. A path that was once
# tracked and is gone now is drift; a path that was never tracked is a plan.
# This check flags only the first kind, so it needs no exemption for planned
# files and no judgment call. Dated records (`-YYYY-MM-DD.md`, `-YYYY-MM.md`)
# are left alone: they describe the tree as it was on their date.

_MOVED_REF_PATTERN = re.compile(
    r"`((?:src|config|scripts|docs|db|dashboard|tests|agents|elixir|governance_core"
    r"|skills|commands)/[^`\s]+)`"
)
# A markdown link, with or without a title or angle brackets. .md targets are
# included: check_relative_links reads only the plain `[x](path.md)` form.
_MOVED_REF_LINK_PATTERN = re.compile(
    r"\]\(\s*<?([^)\s#>]+)>?(?:#[^)\s]*)?(?:\s+(?:\"[^\"]*\"|'[^']*'))?\s*\)"
)
_MOVED_REF_DATED_DOC = re.compile(r"-\d{4}-\d{2}(?:-\d{2})?\.md$")
_MOVED_REF_BASELINE = Path("scripts") / "diagnostics" / "doc_moved_refs_baseline.txt"


def _paths_once_tracked() -> set[str] | None:
    """Paths git has recorded as deleted or renamed away, or None if unknown.

    None means the history is not available (a shallow clone or no git), and
    the caller must say so instead of reporting a clean result.
    """
    try:
        shallow = subprocess.run(
            ["git", "rev-parse", "--is-shallow-repository"],
            cwd=REPO_ROOT, capture_output=True, text=True, check=True,
        ).stdout.strip()
        if shallow != "false":
            return None
        out = subprocess.run(
            ["git", "log", "--diff-filter=DR", "--name-status", "--format=", "-M"],
            cwd=REPO_ROOT, capture_output=True, text=True, check=True,
        ).stdout
    except (OSError, subprocess.CalledProcessError):
        return None
    gone = set()
    for line in out.splitlines():
        parts = line.split("\t")
        if len(parts) >= 2 and parts[0][:1] in ("D", "R"):
            gone.add(parts[1])
    return gone


def _load_moved_ref_baseline() -> set[tuple[str, str]]:
    path = REPO_ROOT / _MOVED_REF_BASELINE
    if not path.exists():
        return set()
    entries = set()
    for line in path.read_text().splitlines():
        if not line.strip() or line.startswith("#"):
            continue
        doc, _, ref = line.partition("\t")
        entries.add((doc, ref))
    return entries


def check_moved_refs(
    md_files: list[Path],
    once_tracked: set[str],
    baseline: set[tuple[str, str]] | None = None,
) -> list[str]:
    baseline = baseline or set()
    warnings = []
    for fpath in md_files:
        rel = fpath.relative_to(REPO_ROOT)
        if _MOVED_REF_DATED_DOC.search(rel.name) or "archive" in rel.parts:
            continue
        if rel.name.endswith(_REVIEW_SUFFIXES):
            continue
        seen = set()
        for i, line in enumerate(fpath.read_text(errors="replace").splitlines(), 1):
            refs = [
                _strip_ref_locator(m.group(1).rstrip(".,;:)"))
                for m in _MOVED_REF_PATTERN.finditer(line)
            ]
            for m in _MOVED_REF_LINK_PATTERN.finditer(line):
                target = m.group(1)
                if _ABSOLUTE_URL.match(target):
                    continue
                target = _strip_ref_locator(target)
                # A link may be written relative to the document or to the repo
                # root; either reading that names a once-tracked path counts.
                # A link may be written relative to the document or to the repo
                # root. If either reading resolves, the link is fine.
                readings = [
                    r
                    for r in (
                        os.path.normpath(os.path.join(rel.parent.as_posix(), target)),
                        os.path.normpath(target),
                    )
                    if not r.startswith("..")
                ]
                if any((REPO_ROOT / r).exists() for r in readings):
                    continue
                refs.extend(Path(r).as_posix() for r in readings)
            for ref_path in refs:
                if ref_path in seen or any(c in ref_path for c in "*<>{}"):
                    continue
                seen.add(ref_path)
                if ref_path not in once_tracked or (REPO_ROOT / ref_path).exists():
                    continue
                if (rel.as_posix(), ref_path) in baseline:
                    continue
                warnings.append(
                    f"  {rel}:{i}: `{ref_path}` was moved or deleted; "
                    "point at where it is now, or name it in plain words without the path"
                )
    return warnings


# --- Check 1b: Broken relative .md links ---
#
# check_dead_refs only matches paths that START with a known repo root
# ({src,config,scripts,docs,db,dashboard}/...). Bare or relative markdown
# links to sibling docs — `[x](OPERATOR_RUNBOOK.md)`, `[x](../FOO.md)`,
# `[x](./bar.md)` — never matched those patterns, so a wrong relative path
# (e.g. a doc moved between `docs/` and `docs/operations/` keeping a stale
# link) slipped through silently. This check resolves such links against the
# linking file's own directory. Same skip surface as the dead-ref check:
# proposals/specs/handoffs/plans and plan.md reference paths that don't (yet)
# exist by design, so they stay exempt.

_REL_MD_LINK = re.compile(r"\]\((\.{0,2}/?[^)\s#]+\.md)(?:#([^)\s]*))?\)")
_SAME_FILE_ANCHOR = re.compile(r"\]\(#([^)\s]+)\)")
_GH_MASTER_LINK = re.compile(
    r"https://github\.com/cirwel/unitares/(?:blob|tree)/master/"
    r"([^)\]\s?#\"`>]+)(?:\?[^)\]\s#\"`>]*)?(?:#([^)\]\s\"`>]*))?"
)
_ABSOLUTE_URL = re.compile(r"^[a-z][a-z0-9+.\-]*://|^mailto:", re.IGNORECASE)
_REPO_ROOT_PREFIXES = ("src/", "config/", "scripts/", "docs/", "db/", "dashboard/")
_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*#*\s*$")
_FENCE_RE = re.compile(r"^(\s*)(`{3,}|~{3,})")
_HTML_ID_RE = re.compile(r'\b(?:id|name)\s*=\s*["\']([^"\']+)["\']', re.IGNORECASE)
_COMPAT_STUB_RE = re.compile(
    r"(?:\*\*Status:\*\*\s*(?:Compatibility (?:redirect|locator)|Superseded pointer)"
    r"|— compatibility stub\b|> \*\*Compatibility locator\.)",
    re.IGNORECASE,
)
_STUB_LINK_EXEMPT_FILES = {
    "docs/README.md",
    "docs/dev/CANONICAL_SOURCES.md",
    # SHA-256-pinned pre-registered protocol (pilot-manifest-v1.example.json).
    "docs/proposals/eisv-incremental-value-ablation-v1.md",
}


def _github_heading_slug(heading_text: str) -> str:
    s = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", heading_text)
    s = re.sub(r"`([^`]+)`", r"\1", s)
    s = re.sub(r"[*~]+", "", s)
    s = re.sub(r"<[^>]+>", "", s)
    s = s.strip().lower()
    s = re.sub(r"[^\w\s-]", "", s)
    return s.replace(" ", "-")


def _extract_markdown_anchors(md_path: Path) -> set[str]:
    anchors: set[str] = set()
    counts: dict[str, int] = {}
    in_fence = False
    fence_char = ""
    fence_len = 0
    for line in md_path.read_text(errors="replace").splitlines():
        fence_match = _FENCE_RE.match(line)
        if fence_match:
            marker = fence_match.group(2)
            if not in_fence:
                in_fence = True
                fence_char = marker[0]
                fence_len = len(marker)
            elif marker[0] == fence_char and len(marker) >= fence_len:
                in_fence = False
            continue
        if in_fence:
            continue
        for id_match in _HTML_ID_RE.finditer(line):
            anchors.add(id_match.group(1).lower())
        heading_match = _HEADING_RE.match(line)
        if heading_match:
            base = _github_heading_slug(heading_match.group(2))
            if not base:
                continue
            seen = counts.get(base, 0)
            counts[base] = seen + 1
            anchors.add(base if seen == 0 else f"{base}-{seen}")
    return anchors


def _is_compatibility_stub(md_path: Path) -> bool:
    text = md_path.read_text(errors="replace")
    return len(text.splitlines()) <= 30 and bool(_COMPAT_STUB_RE.search(text))


def check_relative_links(md_files: list[Path]) -> list[str]:
    warnings = []
    anchors_cache: dict[Path, set[str]] = {}
    stub_cache: dict[Path, bool] = {}

    def _get_anchors(target: Path) -> set[str]:
        if target not in anchors_cache:
            anchors_cache[target] = _extract_markdown_anchors(target)
        return anchors_cache[target]

    def _get_is_stub(target: Path) -> bool:
        if target not in stub_cache:
            stub_cache[target] = _is_compatibility_stub(target)
        return stub_cache[target]

    for fpath in md_files:
        rel = fpath.relative_to(REPO_ROOT)
        if rel.as_posix() in _DEAD_REF_SKIP_FILES:
            continue
        if any(d in rel.parts for d in _REL_LINK_SKIP_DIRS):
            continue
        if rel.name.endswith(_REVIEW_SUFFIXES):
            continue
        for i, line in enumerate(fpath.read_text(errors="replace").splitlines(), 1):
            for sm in _SAME_FILE_ANCHOR.finditer(line):
                frag = sm.group(1)
                if frag and frag.lower() not in _get_anchors(fpath.resolve()):
                    warnings.append(
                        f"  {rel}:{i}: broken same-file anchor `#{frag}`"
                    )

            for match in _REL_MD_LINK.finditer(line):
                link = match.group(1)
                fragment = match.group(2) or ""
                # Absolute URLs are not filesystem paths. The pattern's
                # `\.{0,2}/?` prefix is optional, so a bare
                # `https://host/x.md` also matches; without this guard it
                # resolves against the doc's parent and reports as broken.
                # agents/sdk/README.md needs absolute links because PyPI
                # renders it as the package description, outside the repo.
                if _ABSOLUTE_URL.match(link):
                    continue
                # Repo-root-prefixed links are normally handled by
                # check_dead_refs -- but only if that check actually looks at
                # this file. When the two skip sets differ, delegating blindly
                # drops the link on the floor: a `[x](docs/gone.md)` inside
                # docs/proposals/ was invisible to BOTH checks, since this one
                # delegated it away and check_dead_refs skips proposals.
                # So delegate only where the delegate is actually looking.
                if link.startswith(_REPO_ROOT_PREFIXES):
                    repo_target = REPO_ROOT / link
                    if not any(
                        d in rel.parts for d in (_DEAD_REF_SKIP_DIRS | {"archive"})
                    ):
                        if not repo_target.is_file():
                            continue
                        target = repo_target.resolve()
                    else:
                        # check_dead_refs will not see this file; resolve from the
                        # repo root ourselves rather than lose the link.
                        if not repo_target.exists():
                            warnings.append(
                                f"  {rel}:{i}: broken repo-root link `{link}`"
                            )
                            continue
                        target = repo_target.resolve()
                else:
                    # Operator-local handoffs are gitignored; cited by name as
                    # provenance (same exemption as the dead-ref check).
                    if "handoffs/" in link:
                        continue
                    if any(c in link for c in "*<>{}"):
                        continue
                    target = (fpath.parent / link).resolve()
                    if not target.exists():
                        warnings.append(f"  {rel}:{i}: broken relative link `{link}`")
                        continue

                if target.is_file():
                    if fragment and fragment.lower() not in _get_anchors(target):
                        warnings.append(
                            f"  {rel}:{i}: broken anchor `#{fragment}` in link `{link}#{fragment}`"
                        )
                    if (
                        _get_is_stub(target)
                        and rel.as_posix() not in _STUB_LINK_EXEMPT_FILES
                        and not re.search(r"\d{4}-\d{2}-\d{2}", rel.name)
                    ):
                        warnings.append(
                            f"  {rel}:{i}: link to compatibility stub `{link}` (link to canonical target instead)"
                        )
    return warnings


def check_github_master_links(md_files: list[Path]) -> list[str]:
    """Verify github.com/cirwel/unitares/(blob|tree)/master/<path>[#anchor] links."""
    warnings = []
    anchors_cache: dict[Path, set[str]] = {}
    stub_cache: dict[Path, bool] = {}

    def _get_anchors(target: Path) -> set[str]:
        if target not in anchors_cache:
            anchors_cache[target] = _extract_markdown_anchors(target)
        return anchors_cache[target]

    def _get_is_stub(target: Path) -> bool:
        if target not in stub_cache:
            stub_cache[target] = _is_compatibility_stub(target)
        return stub_cache[target]

    for fpath in md_files:
        rel = fpath.relative_to(REPO_ROOT)
        if rel.as_posix() in _DEAD_REF_SKIP_FILES:
            continue
        if any(d in rel.parts for d in _REL_LINK_SKIP_DIRS):
            continue
        if rel.name.endswith(_REVIEW_SUFFIXES):
            continue
        for i, line in enumerate(fpath.read_text(errors="replace").splitlines(), 1):
            for gm in _GH_MASTER_LINK.finditer(line):
                gpath = gm.group(1)
                gfrag = gm.group(2) or ""
                if not gfrag:
                    gpath = gpath.rstrip(".,;:!?'")
                else:
                    gfrag = gfrag.rstrip(".,;:!?'")
                if any(c in gpath for c in "*<>{}"):
                    continue
                gtarget = (REPO_ROOT / gpath).resolve()
                if not gtarget.exists():
                    warnings.append(
                        f"  {rel}:{i}: broken master link `{gm.group(0)}`"
                    )
                    continue
                if gtarget.is_file() and gtarget.suffix == ".md":
                    if gfrag and gfrag.lower() not in _get_anchors(gtarget):
                        warnings.append(
                            f"  {rel}:{i}: broken anchor `#{gfrag}` in link `{gm.group(0)}`"
                        )
                    if (
                        _get_is_stub(gtarget)
                        and rel.as_posix() not in _STUB_LINK_EXEMPT_FILES
                        and not re.search(r"\d{4}-\d{2}-\d{2}", rel.name)
                    ):
                        warnings.append(
                            f"  {rel}:{i}: link to compatibility stub `{gm.group(0)}` (link to canonical target instead)"
                        )
    return warnings


# --- Check 1c: Index orphans ---
#
# A doc under docs/ that no other .md and no code file references by name is
# effectively unreachable — the curated README indexes drift behind new files
# and the doc goes undiscovered (the 2026-06 audit found ~9 such orphans).
# Dated point-in-time records (`*-YYYY-MM-DD.md`) are exempt: they are
# deliberately preserved in place and may legitimately be unlinked. README
# files are index roots, not index targets.

_DATED_RECORD = re.compile(r"-\d{4}-\d{2}-\d{2}\.md$")
_ORPHAN_SKIP_NAMES = {"README.md"}
_REF_SCAN_EXTS = {".md", ".py", ".ex", ".exs", ".sh", ".js", ".ts", ".toml", ".txt"}
_MD_BASENAME = re.compile(r"([\w.\-/]+\.md)")


def _collect_md_basename_refs() -> dict[str, set[str]]:
    """Map every referenced `*.md` basename → the set of files that mention it.

    Scans docs and code alike so a doc cited only from `src/` (e.g.
    `lineage-causal-only-semantics.md` from a lifecycle handler) is not a
    false orphan. Uses `git ls-files` when `REPO_ROOT` is a git checkout and
    falls back to `os.walk` for standalone/tmp_path directories.
    """
    refs: dict[str, set[str]] = {}
    if (REPO_ROOT / ".git").exists():
        proc = subprocess.run(
            [
                "git",
                "-C",
                str(REPO_ROOT),
                "ls-files",
                "-z",
                "--cached",
                "--others",
                "--exclude-standard",
            ],
            capture_output=True,
        )
        if proc.returncode == 0:
            for raw in proc.stdout.split(b"\0"):
                if not raw:
                    continue
                rel = raw.decode("utf-8", errors="surrogateescape")
                rel_path = Path(rel)
                if rel_path.suffix not in _REF_SCAN_EXTS:
                    continue
                parts = rel_path.parts
                if any(
                    _skip_scan_dir(REPO_ROOT / Path(*parts[:idx]))
                    for idx in range(1, len(parts))
                ):
                    continue
                fpath = REPO_ROOT / rel_path
                try:
                    text = fpath.read_text(errors="replace")
                except OSError:
                    continue
                if ".md" not in text:
                    continue
                for m in _MD_BASENAME.finditer(text):
                    refs.setdefault(os.path.basename(m.group(1)), set()).add(rel)
            return refs

    for root, dirs, files in os.walk(REPO_ROOT):
        dirs[:] = [d for d in dirs if not _skip_scan_dir(Path(root) / d)]
        for fn in files:
            if Path(fn).suffix not in _REF_SCAN_EXTS:
                continue
            fpath = Path(root) / fn
            try:
                text = fpath.read_text(errors="replace")
            except OSError:
                continue
            if ".md" not in text:
                continue
            rel = fpath.relative_to(REPO_ROOT).as_posix()
            for m in _MD_BASENAME.finditer(text):
                refs.setdefault(os.path.basename(m.group(1)), set()).add(rel)
    return refs


def check_index_orphans(md_files: list[Path]) -> list[str]:
    refs = _collect_md_basename_refs()
    warnings = []
    for fpath in md_files:
        rel = fpath.relative_to(REPO_ROOT)
        if not rel.parts or rel.parts[0] != "docs":
            continue
        if rel.name in _ORPHAN_SKIP_NAMES or "handoffs" in rel.parts:
            continue
        if _DATED_RECORD.search(rel.name):
            continue
        # "Referenced" = mentioned by some file other than itself.
        mentioning = refs.get(rel.name, set()) - {rel.as_posix()}
        if not mentioning:
            warnings.append(
                f"  {rel}: orphan — not linked from any index/doc or referenced in code"
            )
    return warnings


# --- Check 2: Ghost tools ---


def _load_tool_names() -> set[str]:
    """Load canonical tool names from this repo's registry.

    Discovers names from these sources:
    - The ToolMeta records in src/tool_meta.py (the roster: every registered
      tool and workflow alias; the wire list in src/tool_schemas.py derives
      from it since 2026-09-07, so the scan of that file below finds only
      what its comments and helpers quote)
    - Quoted names in src/tool_schemas.py
    - Aliases in src/mcp_handlers/tool_stability.py
    - @mcp_tool("name") decorator usages anywhere under src/ (catches tools
      that are registered via decorator but not yet hand-listed in TOOL_ORDER —
      missing them caused real ghost-tool false positives, e.g.
      list_process_bindings flagged in commands/diagnose.md though it ships
      registered at src/mcp_handlers/identity/process_binding_handler.py).
    - HANDLERS dict in src/anima_mcp/tool_registry.py (for anima-mcp checkout)
    """
    names = set()

    # One record per advertised name in src/tool_meta.py. The action routers
    # (knowledge, observe, agent, ...) are declared through action_router(),
    # not @mcp_tool("name"), so this is the scan that knows them.
    meta = REPO_ROOT / "src" / "tool_meta.py"
    if meta.exists():
        for m in re.finditer(r'ToolMeta\(\s*"(\w+)"', meta.read_text()):
            names.add(m.group(1))

    # Quoted names in src/tool_schemas.py
    schemas = REPO_ROOT / "src" / "tool_schemas.py"
    if schemas.exists():
        for m in re.finditer(r'"(\w+)"', schemas.read_text()):
            names.add(m.group(1))

    # Aliases from tool_stability.py
    stability = REPO_ROOT / "src" / "mcp_handlers" / "tool_stability.py"
    if stability.exists():
        text = stability.read_text()
        for m in re.finditer(r'"(\w+)":\s*ToolAlias', text):
            names.add(m.group(1))

    # @mcp_tool("name", ...) decorator usages under src/
    src_dir = REPO_ROOT / "src"
    if src_dir.exists():
        decorator_pat = re.compile(r'@mcp_tool\(\s*"(\w+)"')
        for root, _dirs, files in os.walk(src_dir):
            for f in files:
                if not f.endswith(".py"):
                    continue
                try:
                    text = (Path(root) / f).read_text(errors="replace")
                except Exception:
                    continue
                for m in decorator_pat.finditer(text):
                    names.add(m.group(1))

    # anima-mcp: HANDLERS dict in tool_registry.py
    registry = REPO_ROOT / "src" / "anima_mcp" / "tool_registry.py"
    if registry.exists():
        text = registry.read_text()
        for m in re.finditer(r'"(\w+)":\s*handle_', text):
            names.add(m.group(1))

    return names


# Common words and internal functions that appear in backticks but aren't MCP tools
_TOOL_ALLOWLIST = {
    "master",
    "main",
    "true",
    "false",
    "null",
    "none",
    "ok",
    "proceed",
    "guide",
    "pause",
    "reject",  # verdict names
    "open",
    "resolved",
    "archived",  # status names
    "convergent",
    "divergent",
    "mixed",  # task types
    "note",
    "insight",
    "bug_found",
    "improvement",
    "analysis",
    "pattern",  # discovery types
    "comfortable",
    "tight",
    "critical",  # margin levels
    "high",
    "low",
    "boundary",  # basin names
    "postgres",
    "redis",
    "age",
    "docker",  # infra
    "smoke",
    "pytest",  # test
    "export",  # consolidated tool (registered as action, not standalone)
    "get_db",  # internal DB helper, not an MCP tool
    "create_task",  # asyncio.create_task(), not an MCP tool
    "str",
    "float",
    "int",
    "bool",
    "dict",
    "list",
    "set",
    "tuple",  # Python casts
    "acquire",
    "release",  # asyncio.Lock / Semaphore methods
    "accept",  # socket.accept(), TLS accept
    "getAuthToken",  # JS dashboard helper
    "load",
    "retheme",
    "applyEvent",
    "notifyNew",
    "refreshActive",  # dashboard hooks
}

# Files/dirs where ghost tool warnings are noise (plans, specs, internal
# analysis docs that reference implementation details by name as part of
# the analysis — the names are correct internal-function references, not
# MCP-tool claims).
_GHOST_SKIP_DIRS = {
    "plans",
    "superpowers",
    "specs",
    "handoffs",
    "ontology",
    "proposals",
}

# Individual files (not whole dirs) where ghost-tool warnings are noise.
# The dormant-capability-registry is, by definition, a catalogue of internal
# functions referenced by name — the same "implementation details named as
# part of analysis" rationale as _GHOST_SKIP_DIRS, but it lives under
# operations/ where most docs ARE runbooks that legitimately name real MCP
# tools (so a ghost there is a real bug). Skip this one file by name rather
# than blinding the check across all of operations/.
_GHOST_SKIP_FILES = {"docs/operations/dormant-capability-registry.md"}


_GHOST_DEV_OPS_FILES = {"AGENTS.md", "CLAUDE.md"}
_GHOST_DEV_OPS_PREFIXES = ("docs/dev/", "docs/operations/", "docs/guides/")
_FIRST_PARTY_SYMBOL_DIRS = ("src", "governance_core", "scripts", "dashboard", "elixir")


def _is_dev_ops_doc(rel: Path) -> bool:
    rel_posix = rel.as_posix()
    return rel_posix in _GHOST_DEV_OPS_FILES or rel_posix.startswith(_GHOST_DEV_OPS_PREFIXES)


def _is_first_party_code_symbol(name: str) -> bool:
    """True if `name` is a Python builtin or a real function/class in first-party
    repo code (`src/`, `governance_core/`, `scripts/`, `dashboard/`, `elixir/`,
    excluding `agents/sdk/`). Reads `REPO_ROOT` dynamically at call time.
    """
    if not name or not re.fullmatch(r"\w+", name):
        return False
    if hasattr(builtins, name):
        return True

    existing_dirs = [d for d in _FIRST_PARTY_SYMBOL_DIRS if (REPO_ROOT / d).is_dir()]
    if not existing_dirs:
        return False

    escaped = re.escape(name)
    py_grep = (
        rf"^[[:space:]]*(async[[:space:]]+)?def[[:space:]]+{escaped}[[:space:]]*\("
        rf"|^[[:space:]]*class[[:space:]]+{escaped}([^[:alnum:]_]|$)"
    )
    ex_grep = rf"^[[:space:]]*(defp?|defmacro)[[:space:]]+{escaped}([^[:alnum:]_]|$)"
    js_grep = (
        rf"^[[:space:]]*(export[[:space:]]+)?(async[[:space:]]+)?function[[:space:]]+{escaped}[[:space:]]*\("
        rf"|^[[:space:]]*(export[[:space:]]+)?(const|let|var)[[:space:]]+{escaped}[[:space:]]*="
    )
    if (REPO_ROOT / ".git").exists():
        lang_queries = (
            (py_grep, (".py",)),
            (ex_grep, (".ex", ".exs")),
            (js_grep, (".js", ".mjs", ".ts", ".html")),
        )
        grep_ok = True
        for grep_re, exts in lang_queries:
            specs = [
                spec
                for d in existing_dirs
                for ext in exts
                for spec in (f":(glob){d}/*{ext}", f":(glob){d}/**/*{ext}")
            ]
            try:
                proc = subprocess.run(
                    ["git", "-C", str(REPO_ROOT), "grep", "-I", "-q", "-E", grep_re, "--", *specs],
                    capture_output=True,
                )
            except OSError:
                grep_ok = False
                break
            if proc.returncode == 0:
                return True
            if proc.returncode != 1:
                grep_ok = False
                break
        if grep_ok:
            return False

    py_pat = re.compile(
        rf"(?m)^[ \t]*(?:(?:async[ \t]+)?def[ \t]+{escaped}[ \t]*\(|class[ \t]+{escaped}(?:[^0-9A-Za-z_]|$))"
    )
    ex_pat = re.compile(rf"(?m)^[ \t]*(?:defp?|defmacro)[ \t]+{escaped}(?:[^0-9A-Za-z_]|$)")
    js_pat = re.compile(
        rf"(?m)^[ \t]*(?:export[ \t]+)?(?:(?:async[ \t]+)?function[ \t]+{escaped}[ \t]*\(|(?:const|let|var)[ \t]+{escaped}[ \t]*=)"
    )
    for sub in existing_dirs:
        base_dir = REPO_ROOT / sub
        for dirpath, dirs, files in os.walk(base_dir):
            dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
            rel_dir = Path(dirpath).relative_to(REPO_ROOT).as_posix()
            if rel_dir.startswith("agents/sdk"):
                dirs[:] = []
                continue
            for fn in files:
                ext = Path(fn).suffix.lower()
                if ext == ".py":
                    pat = py_pat
                elif ext in {".ex", ".exs"}:
                    pat = ex_pat
                elif ext in {".js", ".mjs", ".ts", ".html"}:
                    pat = js_pat
                else:
                    continue
                try:
                    text = (Path(dirpath) / fn).read_text(encoding="utf-8", errors="replace")
                except OSError:
                    continue
                if pat.search(text):
                    return True
    return False


def check_ghost_tools(md_files: list[Path], tool_names: set[str]) -> list[str]:
    if not tool_names:
        return []  # Can't validate without a registry

    warnings = []
    # Match backtick-quoted identifiers that look like MCP tool calls: `foo()`
    # Only check function-call patterns, not arbitrary backtick-quoted words
    pat = re.compile(r"`(\w+)\(\)`")
    seen = set()
    symbol_cache: dict[str, bool] = {}

    for fpath in md_files:
        # Skip plans/specs — they reference hypothetical code
        rel = fpath.relative_to(REPO_ROOT)
        if rel.as_posix() in _GHOST_SKIP_FILES:
            continue
        if any(d in rel.parts for d in _GHOST_SKIP_DIRS):
            continue
        dev_ops = _is_dev_ops_doc(rel)
        for i, line in enumerate(fpath.read_text(errors="replace").splitlines(), 1):
            for match in pat.finditer(line):
                name = match.group(1)
                if not name or name in seen:
                    continue
                if name in tool_names or name in _TOOL_ALLOWLIST:
                    continue
                if name.startswith(("pi_", "mcp_", "_")):
                    # pi_ = proxy tools, _private = internal functions
                    continue
                if dev_ops:
                    if name not in symbol_cache:
                        symbol_cache[name] = _is_first_party_code_symbol(name)
                    if symbol_cache[name]:
                        continue
                seen.add(name)
                warnings.append(f"  {rel}:{i}: possible ghost tool `{name}`")
    return warnings


# --- Check 3: Hardcoded Tailscale IPs ---

_IP_PATTERN = re.compile(r"100\.\d{1,3}\.\d{1,3}\.\d{1,3}")
# CIDR suffix marks a network spec (e.g. `100.64.0.0/10` is Tailscale CGNAT
# block per RFC 6598), not a specific operator's IP. The linter's job is to
# catch live operator defaults baked into shipping code/docs, not constants
# describing IP-space topology.
_CIDR_AFTER_IP = re.compile(r"100\.\d{1,3}\.\d{1,3}\.\d{1,3}/\d+")


def check_hardcoded_ips(md_files: list[Path]) -> list[str]:
    warnings = []
    seen = set()
    for fpath in md_files:
        for i, line in enumerate(fpath.read_text(errors="replace").splitlines(), 1):
            for match in _IP_PATTERN.finditer(line):
                ip = match.group(0)
                key = (fpath, ip)
                if key in seen:
                    continue
                seen.add(key)
                # Skip placeholder instructions
                if "tailscale status" in line.lower() or "<tailscale-ip>" in line:
                    continue
                # Skip CIDR network-spec constants
                if _CIDR_AFTER_IP.search(line):
                    continue
                # Skip historical-record rows in audit/install docs — table
                # cells marked ✅ resolved or ⏸ deferred describe prior state,
                # not live config. The fix has already been applied; the IP
                # value is preserved for traceability.
                if (
                    "✅ resolved" in line
                    or "⏸ deferred" in line
                    or "historical" in line.lower()
                ):
                    continue
                rel = fpath.relative_to(REPO_ROOT)
                warnings.append(f"  {rel}:{i}: hardcoded Tailscale IP {ip}")
    return warnings


# --- Check 4: Hardcoded counts ---

_COUNT_PATTERN = re.compile(
    r"\d{1,2},\d{3}\+?\s*(?:tests|agents|discoveries|identities|awakenings|check-ins|entries|edges)",
    re.IGNORECASE,
)


def check_hardcoded_counts(md_files: list[Path]) -> list[str]:
    warnings = []
    for fpath in md_files:
        for i, line in enumerate(fpath.read_text(errors="replace").splitlines(), 1):
            for match in _COUNT_PATTERN.finditer(line):
                rel = fpath.relative_to(REPO_ROOT)
                warnings.append(f'  {rel}:{i}: hardcoded count "{match.group(0)}"')
    return warnings


# --- Check 5: Demotion candidates (shipped-status docs in an active location) ---
#
# A planning/RFC doc whose own status says the work shipped, but which still
# lives in an "active" location (docs/proposals/ outside resolved/, or
# docs/ontology/ which is the identity tree), is a demotion candidate: its
# forward-looking body keeps reading as a plan after the thing landed, and the
# subsystem's doc set sprawls. This does NOT auto-demote — it surfaces a triage
# list the operator clears on a real signal (the 2026-06 BEAM/lease thread
# reached ~21 docs this way). Advisory only: never affects the exit code,
# because "should this move to resolved/" is a judgment call, not a defect.
#
# Heuristic, deliberately conservative — requires an explicit shipped marker in
# the doc's own header region (first lines / frontmatter), so a doc that merely
# mentions "deployed" deep in its body does not trip it. A doc that is shipped
# AND still names remaining work is flagged as "partially shipped" (split the
# done part out) rather than "fully shipped" (move it wholesale).

# Anchor docs of docs/ontology/ — living canonical/ledger docs, not plans.
_DEMOTION_SKIP_ONTOLOGY = {
    "README.md",
    "identity.md",
    "plan.md",
    "paper-positioning.md",
    "glossary.md",
    "eisv-proprioception-contract.md",
    "eisv-tested-claims-ledger.md",
    "eisv-decision-records.md",
}

# A doc that already labels itself historical/archived/superseded is honest
# about its status — it is not a stale plan masquerading as current, so it is
# not a demotion candidate even if it also says "shipped". (e.g. s10-fleet-
# aggregation-plan.md: "archived implementation plan ... retained as design
# provenance" — flagging it would be noise.)
_ALREADY_HISTORICAL = re.compile(
    r"\b(archived|superseded|withdrawn|retained as|design provenance|"
    r"historical record|historical provenance|for provenance|deprecated)\b",
    re.IGNORECASE,
)

_SHIPPED_MARKERS = re.compile(
    r"\b(shipped|deployed|landed|merged|in production|live in prod|"
    r"enforcement shipped|complete[d]?|resolved|done)\b",
    re.IGNORECASE,
)

# Negated status claims are evidence that a proposal is still active, not that
# it shipped.  Without stripping these phrases, headers such as "NOT deployed"
# and "No deployed behaviour" become false positives solely because the broad
# shipped-marker regex sees the word after the negation.
_NEGATED_SHIPPED_MARKERS = re.compile(
    r"\b(?:not|no|never)\s+(?:(?:yet|currently|fully)\s+)?"
    r"(?:shipped|deployed|landed|merged|in production|live in prod|"
    r"complete[d]?|resolved|done)\b",
    re.IGNORECASE,
)

# Demotion reviews are an explicit escape hatch for load-bearing current
# contracts that legitimately describe shipped work.  The reason is mandatory:
# a bare "retain" marker would only silence the inventory without recording the
# judgment issue #1605 asks maintainers to preserve.
_DEMOTION_RETAIN_REVIEW = re.compile(
    r"^\s*(?:>\s*)?(?:\*\*)?demotion review(?:\s*\([^)]*\))?\s*:"
    r"(?:\*\*)?\s*retain(?:ed)?\b[^\n]{12,}$",
    re.IGNORECASE | re.MULTILINE,
)

# Some frozen/current contracts cannot be edited merely to add a lifecycle
# banner: doing so re-lints their preserved historical body under the repo-scope
# guard.  A dated lifecycle review in proposals/resolved/ is the sidecar form of
# the same explicit judgment.  Rows must link to the retained doc, start their
# decision with "Retain", and include a substantive reason.
_DEMOTION_REVIEW_ROW = re.compile(
    r"^\|\s*\[[^]]+\]\(([^)]+)\)\s*\|\s*(Retain[^|]*)\|\s*([^|]+)\|\s*$",
    re.IGNORECASE,
)
# Signals the doc still tracks open work — distinguishes "fully shipped" (move
# it) from "partially shipped" (split out the done part, keep the open part).
_ACTIVE_REMAINING = re.compile(
    r"\b(not started|remaining|in progress|in-flight|wip|todo|pending|"
    r"proposed|design-gated|draft|next step|open question|phase [b-z] remains)\b",
    re.IGNORECASE,
)


# A doc cited from this many places is a load-bearing reference (e.g. a
# canonical contract spec like surface-lease-plane-v0.md, 13 inbound) — moving
# it would break references, so it is not a demotion candidate even when its
# status says "shipped." Tuned to keep genuine candidates (beam-coordination-
# kernel.md, 7 inbound) while exempting the few living references above it.
_DEMOTION_LIVING_REF_THRESHOLD = 10


def _demotion_status_region(lines: list[str]) -> str:
    """Return the document's declared status, falling back to its header.

    Demotion is about a document's *own* lifecycle.  Scanning the entire first
    15 lines also picked up unrelated dependency notes such as "PR merged" or a
    link into ``proposals/resolved/``.  Prefer an explicit Markdown/YAML status
    field and include its wrapped continuation lines; older documents without a
    status field keep the conservative header fallback.
    """

    header_lines = lines[:15]
    for index, line in enumerate(header_lines):
        normalized = line.strip()
        if normalized.startswith(">"):
            normalized = normalized[1:].strip()
        normalized = normalized.replace("**", "")
        match = re.match(r"status\s*:\s*(.*)$", normalized, re.IGNORECASE)
        if not match:
            continue

        status_lines = [match.group(1)]
        for continuation in header_lines[index + 1 :]:
            normalized_continuation = continuation.strip()
            if normalized_continuation.startswith(">"):
                normalized_continuation = normalized_continuation[1:].strip()
            normalized_continuation = normalized_continuation.replace("**", "")
            if not normalized_continuation or normalized_continuation == "---":
                break
            # A new ``Field:`` banner ends a wrapped status value.
            if re.match(
                r"[A-Za-z][A-Za-z0-9 _/\-]{0,40}\s*:",
                normalized_continuation,
            ):
                break
            status_lines.append(normalized_continuation)
        return "\n".join(status_lines)

    return "\n".join(header_lines)


def _has_positive_shipped_marker(text: str) -> bool:
    """Return whether *text* makes a non-negated shipped-status claim."""

    without_negations = _NEGATED_SHIPPED_MARKERS.sub("", text)
    return bool(_SHIPPED_MARKERS.search(without_negations))


def _load_demotion_retention_reviews() -> dict[str, str]:
    """Load reasoned retention decisions from dated lifecycle review records."""

    review_dir = REPO_ROOT / "docs" / "proposals" / "archive"
    retained: dict[str, str] = {}
    if not review_dir.is_dir():
        return retained

    repo_root = REPO_ROOT.resolve()
    for review in review_dir.glob("demotion-review-*.md"):
        for line in review.read_text(errors="replace").splitlines():
            match = _DEMOTION_REVIEW_ROW.match(line)
            if not match:
                continue
            target_text, _decision, reason = match.groups()
            target_text = target_text.split("#", 1)[0]
            target = Path(target_text)
            if target.is_absolute() or "://" in target_text:
                continue
            resolved_target = (review.parent / target).resolve()
            try:
                relative_target = resolved_target.relative_to(repo_root).as_posix()
            except ValueError:
                continue
            reason = reason.strip()
            if len(reason) < 20:
                continue
            retained[relative_target] = reason
    return retained


def check_demotion_candidates(md_files: list[Path]) -> list[str]:
    refs = _collect_md_basename_refs()
    reviewed_retentions = _load_demotion_retention_reviews()
    warnings = []
    for fpath in md_files:
        rel = fpath.relative_to(REPO_ROOT)
        parts = rel.parts
        if not parts or parts[0] != "docs":
            continue
        # Scope: current proposals and ontology, excluding historical records.
        in_proposals = "proposals" in parts and not {"archive", "resolved"}.intersection(parts)
        in_ontology = "ontology" in parts
        if not (in_proposals or in_ontology):
            continue
        if rel.name == "README.md":
            continue
        # Living reference (cited widely by other docs) — not a stale plan to
        # move. Count doc-to-doc citations only; code/test mentions of a
        # filename don't make a planning doc a load-bearing reference.
        inbound = {
            m
            for m in refs.get(rel.name, set())
            if m.startswith("docs/") and m.endswith(".md") and m != rel.as_posix()
        }
        if len(inbound) >= _DEMOTION_LIVING_REF_THRESHOLD:
            continue
        if _DATED_RECORD.search(rel.name):
            # Dated point-in-time records are kept in place by design; a shipped
            # status on a record is correct, not a demotion signal.
            continue
        if in_ontology and rel.name in _DEMOTION_SKIP_ONTOLOGY:
            continue
        if rel.as_posix() in reviewed_retentions:
            continue
        # Status/header region only: frontmatter + the first prose lines, where
        # docs put **Status:** / **Last Updated:** banners.
        lines = fpath.read_text(errors="replace").splitlines()
        header = "\n".join(lines[:15])
        if _DEMOTION_RETAIN_REVIEW.search(header):
            continue
        status = _demotion_status_region(lines)
        if not _has_positive_shipped_marker(status):
            continue
        # Already honest about being historical → not a stale-plan candidate.
        if _ALREADY_HISTORICAL.search(header):
            continue
        loc = "ontology/ (identity tree)" if in_ontology else "proposals/"
        if _ACTIVE_REMAINING.search(status):
            warnings.append(
                f"  {rel}: partially shipped in {loc} — split the shipped part "
                f"to archive/ (or a stub) and keep only the open work forward-looking"
            )
        else:
            warnings.append(
                f"  {rel}: reads fully shipped in {loc} — consider moving to "
                f"proposals/archive/, or stub + point at the live canonical doc"
            )
    return warnings


# --- Main ---

# --- Check 6: Contested claims (corrected facts that must not reappear) ---
#
# Every finding in the 2026-07-02 README coherence audit was the same failure
# shape: an architecture fact got corrected (e.g. PR #1235's verdict-driver
# inversion), some prose copies were updated, and the stale copies kept
# asserting the old claim. Files exist and links resolve, so the other checks
# stay green — only the *sentence* is wrong. This check pins the known
# corrected claims as deny-patterns so the stale wording becomes a warning the
# moment it reappears anywhere reader-facing.
#
# The canonical wording for each claim lives in the "Contested claims
# registry" section of docs/dev/CANONICAL_SOURCES.md — add a row there when
# adding a pattern here. Patterns are deliberately narrow (exact stale
# phrasings observed in the wild), not topic filters: prose *about* warmup or
# Redis is fine; the specific corrected assertion is not.
#
# Scope: reader-facing surfaces only. Historical/internal research prose
# (docs/proposals/) may legitimately quote superseded claims as provenance;
# CANONICAL_SOURCES.md quotes them by design.

# A line carrying one of these words states the posture or names a pause that
# is already in force, so the unconditional-pause rule below skips it.
_PAUSE_QUALIFIER = (
    r"(?:\benforc\w*|\bobserve[ds]?\b|\bpostures?\b|\bapplied\b|\bdurable\b"
    r"|UNITARES_POLICY_ACTUATION)"
)

_CONTESTED_CLAIMS: list[tuple[re.Pattern, str]] = [
    (
        re.compile(
            r"\bODE\s*\(diagnostic only\)"
            r"|parallel ODE model is diagnostic by default"
            r"|Each score is self-relative after warmup",
            re.IGNORECASE,
        ),
        "corrected EISV semantics: raw coordinates are weighted indices; "
        "risk assessment adds baseline comparisons, and ODE state still feeds "
        "structural policy checks — see EISV_COMPUTATION.md and the registry",
    ),
    (
        re.compile(
            r"Whether EISV moves out of the core is an open proposal",
            re.IGNORECASE,
        ),
        "corrected: the EISV/core direction was adopted on 2026-10-10; "
        "staged authorization and governed-review conditions still govern "
        "implementation — see eisv-core-boundary-v0.md and the registry",
    ),
    (
        re.compile(
            r"Runtime governance for (?:heterogeneous|long-lived) AI[- ]agent"
            r"|Infrastructure for long-lived AI[- ]agent"
            r"|runtime state telemetry for long-lived AI[- ]agent",
            re.IGNORECASE,
        ),
        "retired public tagline: the product sentence is the README's — "
        "'Accountability infrastructure for long-running AI agents.' — and "
        "every surface copies it verbatim; see the registry and the site's "
        "EDITORIAL.md",
    ),
    (
        re.compile(
            r"Governed pauses are delivered"
            r"|UNITARES governs any agent that checks in"
            r"|self-hosted accountability infrastructure for operators running",
            re.IGNORECASE,
        ),
        "corrected: since v4.0.0 (#3131) the default policy-actuation posture is "
        "observe, so a pause is recorded, not delivered, unless an operator opts "
        "into enforce; the old operator-first definition left the README in "
        "#3380; see INTERFACE_CONTRACT.md, the glossary and the registry",
    ),
    (
        re.compile(r"that argument has a measured failure rate", re.IGNORECASE),
        "corrected: a static hint inventory has no observed failure-rate "
        "denominator; review caller/profile reachability and severity separately",
    ),
    # The stale Redis-primary rule lives in _CONTESTED_PARAGRAPH_CLAIMS below so
    # wrapped multi-line prose (like PLAYBOOK.md) is caught too.
    (
        # Case-sensitive on purpose: lowercase "age" is an ordinary word.
        re.compile(
            r"\bAGE\b(?:\s+\*?extension\*?)?\s+is\s+(?:\*\*)?required\b"
            r"|\bAGE\s*\(required\)"
            r"|\bPostgreSQL\s*\+\s*AGE\b"
            r"|\b(?:requires?|needs?)\s+the\s+AGE\s+backend\b"
            r"|\bAGE\s+backend\s+only\b"
            r"|\bwithout\s+the\s+AGE\s+extension\b"
        ),
        "corrected: Apache AGE is retired as a required extension; plain "
        "PostgreSQL (pgcrypto, pg_trgm; optional pgvector) is the sole "
        "canonical backend (UNITARES_KNOWLEDGE_BACKEND=postgres)",
    ),
    (
        re.compile(r"schema auto.?creates|schema is auto.?created", re.IGNORECASE),
        "corrected: the server refuses an uninitialized database; run the "
        "canonical schema bootstrap before restart",
    ),
    (
        re.compile(r"until (?:its|the) first PyPI release", re.IGNORECASE),
        "stale release claim: unitares-sdk 0.1.0 is published on PyPI",
    ),
    (
        re.compile(r"-d\s+['\"]?\{\"tool\"\s*:", re.IGNORECASE),
        "stale REST envelope: /v1/tools/call accepts `name` plus `arguments`, "
        "not `tool`",
    ),
    (
        re.compile(r"falls back to self-reported signals", re.IGNORECASE),
        "corrected (PR #1235 inversion): the cold-start check-ins (1–5 under "
        "default HU1, 1–2 when hold is off) use the cold-start prior; "
        "behavioral scoring owns later warmup stages once readings arrive",
    ),
    (
        re.compile(r"verdict[^.\n]{0,40}self-report(?:ed)?-driven", re.IGNORECASE),
        "corrected (PR #1235 inversion): the verdict is not self-report-driven",
    ),
    (
        re.compile(
            r"(?:live (?:path|verdict)|warmup) uses fixed universal thresholds",
            re.IGNORECASE,
        ),
        "conflation: under default HU1, check-ins 1–5 use the cold-start prior, "
        "read check-ins 6–27 use behavioral fixed thresholds (or insufficient_reading "
        "if unread), and self-relative scoring starts at check-in 28 (1–2 / 3–24 / 25 "
        "when UNITARES_HOLD_UNREAD_AXES=0; canonical wording in the registry)",
    ),
    (
        re.compile(
            r"(?:during|before) (?:baseline )?warmup.{0,180}?"
            r"(?:verdict|action).{0,60}?(?:falls back to|comes from).{0,80}?"
            r"cold-start",
            re.IGNORECASE | re.DOTALL,
        ),
        "over-broad warmup claim: the cold-start prior owns check-ins 1–5 under "
        "default HU1 (1–2 with hold off); fixed-threshold behavioral scoring owns "
        "read check-ins 6–27 (3–24 with hold off) and self-relative scoring "
        "starts at check-in 28 (25 with hold off)",
    ),
    (
        re.compile(
            r"outcomes? (?:that |an agent )?can(?:not|'t) fake",
            re.IGNORECASE,
        ),
        "overclaim: record_result stores an outcome claim; independence depends "
        "on producer and provenance, and an agent-controlled outcome can be forged",
    ),
    (
        re.compile(
            r"agent can inflate[^.\n]{0,100}but (?:it )?cannot inflate[^.\n]{0,80}"
            r"(?:evidence|results?|success rate)",
            re.IGNORECASE,
        ),
        "overclaim: trusted external evidence is harder to forge, but generic "
        "agent-authored outcome records are not independently verified",
    ),
    # The next three rules are one symmetric pair plus its shared subject. The
    # frozen 2026-08-09 matrix is a NON-DETECTION whose read-specific power is
    # unknown: the 2026-08-23 audit's first simulation used corrupt pairing keys,
    # and the corrected hypothetical geometry is not a bound on the frozen read.
    # It therefore licenses no verdict in EITHER direction. Flagging only the
    # optimistic phrasing turned the lint into a ratchet: prose could get more
    # negative than the evidence, never less.
    (
        re.compile(
            r"current (?:honest )?read is (?:a )?weak (?:early|short-lead) signal",
            re.IGNORECASE,
        ),
        "unsupported in the positive direction: the frozen 2026-08-09 matrix "
        "neither establishes nor excludes a weak signal. The honest state is "
        "unresolved pending the pre-registered 2026-12-01 read "
        "(proposals/eisv-outcome-grounding-stop-rule-v0.md)",
    ),
    (
        re.compile(r"bounds the (?:EISV|score)", re.IGNORECASE),
        "unsupported in the negative direction: a non-detection at unmeasured "
        "power bounds nothing. REVIEWER_GUIDE.md and the stop rule both state "
        "the frozen snapshot is not a standing AUC bound; the attempted power "
        "characterisation and its correction are in "
        "operations/falsifiability-power-audit-2026-08-23.md",
    ),
    (
        re.compile(
            r"(?:outcome-lift evaluation|2026-08-09[^.\n]{0,40})\bis a negative "
            r"result",
            re.IGNORECASE,
        ),
        "overclaim: the frozen 2026-08-09 read is a non-detection and a dated "
        "descriptive snapshot, not a demonstrated negative. Say what it did "
        "not detect, and cite the power audit alongside it",
    ),
    # The same overclaim in the positive direction, on the product claim the
    # negative one is placed next to. The contract ledger records "enforcement
    # is currently protecting the fleet" as UNTESTED (row 27), while row 28
    # reconciles the cited event as verdict-recorded/delivery-suppressed; only
    # "can actuate" is earned. Producing a pause and delivering it are separate
    # events -- 195 of 218 recorded pauses (89.4%) were suppressed at the
    # 2026-08-06 audit.
    # Scoped to the CALL form, deliberately, not to the protocol name near the
    # word "emit". A proximity pattern would fire on the corrected prose itself
    # ("this protocol has no `emit` action") and on the flat action list in
    # docs/operations/tool-surface-audit-2026-09-12.md (finding F4), which is a
    # merged deliverable quoting the pre-correction vocabulary. The copyable call
    # is what a reader actually re-introduces.
    (
        re.compile(
            r"protocol=[\"']?(?:coherence_report|governance_action)[\"']?"
            r"\s*,\s*action=[\"']emit[\"']",
            re.IGNORECASE,
        ),
        "corrected: neither coherence_report nor governance_action has an "
        "'emit' action — coherence_report takes compute/query and "
        "governance_action takes initiate/respond/query/status "
        "(see the CIRS per-protocol actions row in CANONICAL_SOURCES.md)",
    ),
    # docs/guides/CIRS_PROTOCOL.md taught boundary_contract set with these two
    # keys, which no handler reads, so a call written from it stored the
    # defaults (trust partial, policy notify) whatever it asked for. Scoped to
    # the assignment form for the same reason as the entry above: the corrected
    # guide names both keys in backticks to say they were wrong, and a bare-name
    # pattern would fire on that sentence.
    (
        re.compile(r"\b(?:trust_level|void_policy)\s*=\s*[\"']?\w"),
        "corrected: boundary_contract set takes trust_default and "
        "void_response_policy; trust_level and void_policy are read by no "
        "handler, so the call stores partial/notify "
        "(see the CIRS boundary_contract parameters row in CANONICAL_SOURCES.md)",
    ),
    (
        re.compile(r"working circuit breaker", re.IGNORECASE),
        "overclaim: the cited event records a verdict whose delivery was "
        "suppressed, and protection remains untested "
        "(ontology/eisv-proprioception-contract.md "
        "rows 24, 27, 28). The earned claim is that the breaker demonstrably "
        "ACTUATES; say that, and disclose the pause-suppression rate with it",
    ),
    # Unconditional pause claims. Since v4.0.0 (#3131) the default posture is
    # observe: a reading's recommended pause is recorded as guidance and holds
    # nothing, and only enforce (or a pause already in force) holds writes.
    # The 2026-11-28 audit found every pause-claim conflict in hand-written
    # prose; docs/STOP_PATHS.md, generated from src/stop_paths.py, is the
    # table these rules point at. A line that names the posture, enforce,
    # observe, or an applied or durable pause is qualified and is not flagged;
    # the check is one line at a time (one sentence at a time in a JSON string
    # value, see _contested_json_claims), so keep the qualifier on the claim's
    # line.
    (
        re.compile(
            rf"^(?!.*{_PAUSE_QUALIFIER})"
            r".*(?:\bpause[sd]?\s+(?:holds|blocks|refuses|freezes|stops)\s+"
            r"(?:all\s+|your\s+|its\s+|ordinary\s+)?(?:governed\s+)?"
            r"(?:writes|check-ins|updates|shared-memory)"
            r"|\bcan\s+(?:still\s+)?pause\s+(?:you\b|(?:a|the|your)\s+"
            r"(?:later\s+|next\s+)?check-in)"
            r"|`?\bpause`?\s+means\s+(?:stop|halt)"
            r"|\bhalt current approach\b)",
            re.IGNORECASE,
        ),
        "unconditional pause claim: under the default observe posture a "
        "recommended pause is recorded as guidance and holds nothing; only "
        "enforce, or a pause already in force, holds writes. Name the posture "
        "on the same line, or point at STOP_PATHS.md",
    ),
    (
        re.compile(
            r"uses\s+lifetime\s+fleet\s+strategic\s+bins"
            r"|lifetime\s+fleet\s+strategic\s+error"
            r"|the\s+agent-scoped\s+candidate\s+is\s+measurement-only"
            r"|deployed\s+calibration\s+input\s+is\s+a\s+lifetime\s+fleet"
            r"|currently\s+blended\s+into\s+I\s+on\s+the\s+handler\s+path\s+is\s+a\s+lifetime",
            re.IGNORECASE,
        ),
        "corrected (SN1 / UNITARES_PER_AGENT_I_CALIBRATION=1): behavioral I uses "
        "eligible per-agent tactical calibration by default (and holds unread "
        "under HU1), not lifetime fleet strategic bins — see EISV_COMPUTATION.md "
        "and CANONICAL_SOURCES.md",
    ),
    # The loop-cooldown rule is in _CONTESTED_PARAGRAPH_CLAIMS below: its
    # stale sentence was found wrapped across lines.
]

# Claims matched against each paragraph (blank-line separated, lines joined
# with a space) instead of one line at a time, so a sentence wrapped across
# lines is still caught. Use this list only for rules that need no same-line
# qualifier.
_CONTESTED_PARAGRAPH_CLAIMS: list[tuple[re.Pattern, str]] = [
    (
        re.compile(r"only `?uvx unitares`? sets up by itself|plugin that stops two agents editing the same file"
                   r"|their UNITARES plugin asks before each edit", re.I),
        "Check install defaults against the promoted tag. Automatic edit checks require client hooks.",
    ),
    (
        re.compile(r"Claude Code loads edit hooks with the plugin|Claude Code.s plugin includes hooks"
                   r"|Antigravity and Hermes need the layer and a direct entry together"
                   r"|the optional plugin can block simultaneous edits"
                   r"|connect the governance plugin(?:\]\([^)]+\))?,? to add automatic edit leases", re.I),
        "Direct MCP works without client hooks. Describe optional automation separately.",
    ),
    (
        re.compile(r"blocks an edit to a file that another cooperating session has claimed"
                   r"|Agents cannot claim a file or message each other through the server", re.I),
        "MCP file claims are advisory and independent of the plugin's edit leases.",
    ),
    # #3436 made the loop cooldown advisory under observe; it refuses
    # check-ins only under enforce. Stale forms, singular or plural: a
    # cooldown "outside this policy", "independent of" it, an "independent
    # control", or enforced or applied "in both postures" anywhere later in
    # the sentence. A negation (not, never, no longer, n't) or "only"
    # between the subject and the claim marks a correction and is skipped.
    (
        re.compile(
            r"\bloop\s+cooldowns?\s+(?:"
            r"(?:are|is)\s+outside\s+(?:this|the)\s+(?:policy|posture)"
            r"|remains?\s+independent\s+of"
            r"|(?:are|is|remains?)\s+(?:an?\s+)?independent\s+controls?"
            r")"
            r"|\bloop\s+cooldowns?\b"
            r"(?:(?!\b(?:not|never|no\s+longer|only)\b|n't\b)[^.;]){0,160}?"
            r"\b(?:enforced|applied|in\s+force|active)\s+(?:in|under|across)\s+"
            r"(?:both|all|either|every)\s+postures?",
            re.IGNORECASE,
        ),
        "corrected (#3436): a loop cooldown refuses check-ins only under "
        "enforce; under observe a detected loop is recorded as advice. See "
        "STOP_PATHS.md",
    ),
    (
        re.compile(
            r"Redis[^.]{0,40}de-facto\s+primary"
            r"|de-facto\s+primary\s+(?:runtime\s+)?session(?:/identity)?\s+store"
            r"|Redis[^.]{0,30}not\s+optional"
            r"|only\s+in\s+degraded\s+local-only\s+mode\s+without\s+Redis"
            r"|without\s+Redis\s+only\s+in\s+degraded\s+local-only\s+mode",
            re.IGNORECASE,
        ),
        "corrected: PostgreSQL is the primary durable store for identities, "
        "session bindings, onboard pins, identity anchors, OAuth state, and "
        "provider cooldowns; Redis is an optional opt-in cache — see "
        "UNIFIED_ARCHITECTURE.md and the registry",
    ),
]

# Reader-facing scope for the contested-claims check.
_CONTESTED_SKIP_PARTS = ("proposals",)  # internal research/provenance prose
_CONTESTED_SKIP_FILES = {
    "CANONICAL_SOURCES.md",  # quotes the patterns by design
    # Quotes each corrected phrasing verbatim in order to correct it; the
    # was/now table is the record of what these rules exist to prevent.
    "falsifiability-power-audit-2026-08-23.md",
}

# Reader-facing surfaces that are not markdown, so collect_md_files() never
# reaches them. CITATION.cff carried a retired tagline undetected for exactly
# this reason: GitHub renders it in "Cite this repository", but no check
# looked at anything but .md. Paths are repo-relative; a missing one is
# skipped rather than failing, so this list can name optional surfaces.
_CONTESTED_EXTRA_SURFACES: tuple[str, ...] = (
    "CITATION.cff",
    "pyproject.toml",
    "src/tool_modes.py",
    # Agent-facing tool descriptions, served verbatim by list_tools and
    # describe_tool; a stale pause claim here reaches every agent.
    "src/tool_descriptions.json",
    "src/governance_glossary.py",
    "src/cache/redis_client.py",
    "scripts/dev/brand/render_social_preview.py",
)


def check_contested_claims(md_files: list[Path]) -> list[str]:
    warnings = []
    extra = [
        REPO_ROOT / rel
        for rel in _CONTESTED_EXTRA_SURFACES
        if (REPO_ROOT / rel).is_file()
    ]
    for fpath in list(md_files) + extra:
        rel = fpath.relative_to(REPO_ROOT)
        if rel.name in _CONTESTED_SKIP_FILES:
            continue
        if any(part in _CONTESTED_SKIP_PARTS for part in rel.parts):
            continue
        raw = fpath.read_text(errors="replace")
        if fpath.suffix == ".json":
            json_warnings = _contested_json_claims(rel, raw)
            if json_warnings is not None:
                warnings.extend(json_warnings)
                continue
        warnings.extend(_contested_text_claims(rel, raw.splitlines()))
    return warnings


def _contested_text_claims(rel: Path, lines: list[str], *, report_line: int | None = None) -> list[str]:
    """Run the line rules on each line and the paragraph rules on each
    paragraph of ``lines``. ``report_line`` pins every warning to one line
    (a JSON string value is reported where it starts)."""
    warnings = []
    for i, line in enumerate(lines, 1):
        for pattern, reason in _CONTESTED_CLAIMS:
            if pattern.search(line):
                warnings.append(f"  {rel}:{report_line or i}: {reason}")
    for start_line, text, offsets in _paragraphs(lines):
        for pattern, reason in _CONTESTED_PARAGRAPH_CLAIMS:
            for match in pattern.finditer(text):
                # Report the line the match starts on.
                line_no = start_line
                for k, offset in enumerate(offsets):
                    if offset <= match.start():
                        line_no = start_line + k
                warnings.append(f"  {rel}:{report_line or line_no}: {reason}")
    return warnings


_SENTENCE_END = re.compile(r"(?<=[.!?])\s+")


def _contested_json_claims(rel: Path, raw: str) -> list[str] | None:
    """Scan every string value of a JSON surface. A tool description is one
    physical line holding many sentences, so a qualifier anywhere in it would
    exempt all of them under the line rules; here each sentence is its own
    line, so a qualifier exempts only its own sentence. Returns None when the
    file does not parse, so the caller falls back to plain lines."""
    try:
        data = json.loads(raw)
    except ValueError:
        return None
    raw_lines = raw.splitlines()
    warnings = []
    for value in _json_strings(data):
        sentences = [
            sentence
            for line in value.split("\n")
            for sentence in (_SENTENCE_END.split(line) if line.strip() else [""])
        ]
        warnings.extend(
            _contested_text_claims(
                rel, sentences, report_line=_json_value_line(raw_lines, value)
            )
        )
    return warnings


def _json_strings(node):
    if isinstance(node, str):
        yield node
    elif isinstance(node, dict):
        for item in node.values():
            yield from _json_strings(item)
    elif isinstance(node, list):
        for item in node:
            yield from _json_strings(item)


def _json_value_line(raw_lines: list[str], value: str) -> int:
    """The 1-based line where ``value``'s JSON encoding starts, else 1."""
    for ensure_ascii in (True, False):
        needle = json.dumps(value, ensure_ascii=ensure_ascii)[:80]
        for i, line in enumerate(raw_lines, 1):
            if needle in line:
                return i
    return 1


def _paragraphs(lines: list[str]):
    """Yield (first line number, joined text, per-line start offsets) for each
    blank-line separated block of ``lines``. Each line is stripped and joined
    with one space, so a phrase wrapped across lines reads as one."""
    block: list[tuple[int, str]] = []
    for i, line in enumerate(lines + [""], 1):
        if line.strip():
            block.append((i, line.strip()))
            continue
        if block:
            offsets, pos = [], 0
            for _, part in block:
                offsets.append(pos)
                pos += len(part) + 1
            yield block[0][0], " ".join(part for _, part in block), offsets
            block = []


# --- Check 7: Pitch-surface vocabulary (retired framing terms) ---
#
# Cross-surface framing rule for the storefront surfaces an evaluator lands on
# first: the root README, the product definition, and the published landing
# pages describe the deployed mechanism in behavioral terms. Two
# research-lineage adjectives are retired from these surfaces because they
# promise physics the deployed path does not compute: "thermodynamic" (in any
# construction, including negations — planting the word invites the reading
# the sentence denies), and "information-theoretic" outside the verbatim
# companion-paper title. The rule has regressed before on sibling surfaces
# after section rewrites, which is why it is a lint and not a review note.
# Deep docs, essays, proposals, and code keep their vocabulary; only the pitch
# surfaces are in scope.

_PAPER_TITLE = "Information-Theoretic Governance of Heterogeneous Agent Fleets"

_PITCH_VOCABULARY: list[tuple[re.Pattern, str]] = [
    (
        re.compile(r"thermodynamic", re.IGNORECASE),
        "retired pitch vocabulary: describe the deployed mechanism "
        "(auditable behavioral state estimation), not physics framing — "
        "retired even inside a negation",
    ),
    (
        re.compile(r"information[- ]theoretic", re.IGNORECASE),
        "reserved pitch vocabulary: 'information-theoretic' appears on pitch "
        "surfaces only inside the verbatim companion-paper title",
    ),
]


def _is_pitch_surface(rel: Path) -> bool:
    rel_str = rel.as_posix()
    if rel_str in ("README.md", "docs/PRODUCT_DEFINITION.md"):
        return True
    return rel_str.startswith("docs/public-site/")


def check_pitch_vocabulary(md_files: list[Path]) -> list[str]:
    warnings = []
    for fpath in md_files:
        rel = fpath.relative_to(REPO_ROOT)
        if not _is_pitch_surface(rel):
            continue
        for i, line in enumerate(fpath.read_text(errors="replace").splitlines(), 1):
            # Neutralize verbatim citations of the companion-paper title, then
            # lint what remains: a line may cite the title AND separately use a
            # retired term, and the citation must not shield the term.
            checked = line.replace(_PAPER_TITLE, "")
            for pattern, reason in _PITCH_VOCABULARY:
                if pattern.search(checked):
                    warnings.append(f"  {rel}:{i}: {reason}")
    return warnings


def collect_md_files() -> list[Path]:
    md_files = []
    for root, dirs, files in os.walk(REPO_ROOT):
        dirs[:] = [d for d in dirs if not _skip_scan_dir(Path(root) / d)
                   and (Path(root) / d).relative_to(REPO_ROOT) not in SKIP_DIRS_EXACT]
        for f in files:
            if f.endswith(".md") and f not in SKIP_FILES:
                md_files.append(Path(root) / f)
    return sorted(md_files)


def collect_non_proposal_archive_md_files() -> list[Path]:
    """Collect archived docs outside `docs/proposals/archive/` for relative-link checks.

    Historical prose, counts, and bare implementation paths inside `archive/`
    remain out of scope for `collect_md_files()`, but clickable relative `.md`
    links break silently when documents are relocated into `archive/` without
    adjusting `../` depth.
    """
    docs_root = REPO_ROOT / "docs"
    if not docs_root.is_dir():
        return []
    proposal_archive = docs_root / "proposals" / "archive"
    archived: list[Path] = []
    for fpath in docs_root.rglob("*.md"):
        if fpath.name in SKIP_FILES:
            continue
        if fpath.is_relative_to(proposal_archive):
            continue
        rel = fpath.relative_to(REPO_ROOT)
        if "archive" in rel.parts and not any(
            d in rel.parts for d in _REL_LINK_SKIP_DIRS
        ):
            archived.append(fpath)
    return sorted(archived)


def main():
    strict = "--strict" in sys.argv
    show_demotion = "--demotion-candidates" in sys.argv
    md_files = collect_md_files()
    archive_rel_link_files = collect_non_proposal_archive_md_files()
    tool_names = _load_tool_names()

    all_warnings = []

    dead = check_dead_refs(md_files)
    if dead:
        all_warnings.append(("Dead file references", dead))

    once_tracked = _paths_once_tracked()
    if once_tracked is None:
        print("📄 Doc health: moved-file check not run (git history unavailable)")
    else:
        moved = check_moved_refs(md_files, once_tracked, _load_moved_ref_baseline())
        if moved:
            all_warnings.append(("References to moved or deleted files", moved))

    rel_links = check_relative_links(md_files + archive_rel_link_files)
    if rel_links:
        all_warnings.append(("Broken relative .md links", rel_links))

    master_links = check_github_master_links(md_files)
    if master_links:
        all_warnings.append(("Broken GitHub master links", master_links))

    orphans = check_index_orphans(md_files)
    if orphans:
        all_warnings.append(("Index orphans (unreachable docs)", orphans))

    ghosts = check_ghost_tools(md_files, tool_names)
    if ghosts:
        all_warnings.append(("Possible ghost tools", ghosts))

    ips = check_hardcoded_ips(md_files)
    if ips:
        all_warnings.append(("Hardcoded Tailscale IPs", ips))

    counts = check_hardcoded_counts(md_files)
    if counts:
        all_warnings.append(("Hardcoded counts (will go stale)", counts))

    contested = check_contested_claims(md_files)
    if contested:
        all_warnings.append(
            ("Contested claims (corrected facts reappearing)", contested)
        )

    vocab = check_pitch_vocabulary(md_files)
    if vocab:
        all_warnings.append(
            ("Pitch-surface vocabulary (retired framing terms)", vocab)
        )

    # Advisory: surfaced only when requested, never gates the exit code
    # (demotion is a judgment call, not a defect). Printed separately from the
    # warning total so pre-push stays quiet unless an operator is auditing docs.
    demotion = check_demotion_candidates(md_files) if show_demotion else []

    if not all_warnings and not demotion:
        print("📄 Doc health: all clear")
        return 0

    if all_warnings:
        total = sum(len(w) for _, w in all_warnings)
        print(f"📄 Doc health: {total} warning(s)")
        for category, items in all_warnings:
            print(f"\n  {category}:")
            for item in items:
                print(item)
        print()
    else:
        print("📄 Doc health: all clear")

    if demotion:
        print(
            f"📦 Demotion candidates ({len(demotion)}) — advisory, does not fail the check:"
        )
        for item in demotion:
            print(item)
        print()

    return 1 if (strict and all_warnings) else 0


if __name__ == "__main__":
    sys.exit(main())
