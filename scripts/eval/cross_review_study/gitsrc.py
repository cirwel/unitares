"""Read-only local Git access with the registered diff and blame settings.

Section 4.4: "Diff eligible files with Myers, no indent heuristic, no external
diff, no text conversion, no copies or rename detection". Blame uses
``--line-porcelain`` with no whitespace ignoring and no copy or move options.
User and system Git configuration are ignored so local settings cannot alter
diffs; every option the protocol fixes is also passed explicitly.
"""

from __future__ import annotations

import os
import re
import subprocess
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Sequence

from scripts.eval.cross_review_study.core import StudyError

_DIFF_FLAGS = (
    "--no-ext-diff", "--no-textconv", "--no-renames", "--diff-algorithm=myers",
    "--no-indent-heuristic", "--no-color", "--src-prefix=a/", "--dst-prefix=b/",
)


def git_env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k in ("PATH", "HOME", "TMPDIR")}
    env.update({
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_OPTIONAL_LOCKS": "0",
        "GIT_TERMINAL_PROMPT": "0",
        "LC_ALL": "C",
    })
    return env


def git(repo: str, *args: str, input_bytes: bytes | None = None, check: bool = True) -> bytes:
    proc = subprocess.run(
        ["git", "-C", repo, *args], input=input_bytes, capture_output=True, env=git_env(),
        check=False,
    )
    if check and proc.returncode != 0:
        raise StudyError(f"git {' '.join(args[:3])} failed: "
                         f"{proc.stderr.decode('utf-8', 'replace').strip()[:300]}", path=repo)
    return proc.stdout


def blob_at(repo: str, rev: str, path: str) -> bytes | None:
    """The committed bytes of ``path`` at ``rev``, or None when it is not committed there."""
    proc = subprocess.run(["git", "-C", repo, "cat-file", "blob", f"{rev}:{path}"], capture_output=True,
                          env=git_env(), check=False)
    return proc.stdout if proc.returncode == 0 else None


def git_ok(repo: str, *args: str) -> bool:
    proc = subprocess.run(["git", "-C", repo, *args], capture_output=True, env=git_env(),
                          check=False)
    return proc.returncode == 0


def git_version() -> str:
    proc = subprocess.run(["git", "--version"], capture_output=True, env=git_env(), check=True)
    return proc.stdout.decode("utf-8").strip()


#: Repository configuration that would change the registered diff or blame
#: computation even though user and system configuration are ignored: every
#: ``blame.*`` key (for example ``blame.ignoreRevsFile``), every ``diff.*`` key
#: (for example ``diff.indentHeuristic``, which ``git blame`` honours), the big
#: file threshold (files above it diff as binary) and an attributes file.
_ALTERING_CONFIG = re.compile(r"^(?:blame\.|diff\.|core\.bigfilethreshold$|core\.attributesfile$|"
                              r"include\.|includeif\.)", re.IGNORECASE)


def check_repo_config(repo: str) -> None:
    """Refuse repository-local configuration that would alter the registered blame or diffs.

    Section 4.4 fixes the diff settings and ``git blame --line-porcelain`` with no
    whitespace ignoring or copy/move options. User and system configuration are
    already excluded by ``git_env``; a repository's own configuration is still
    read by Git, so the runner refuses rather than let it change blame origins.
    """
    out = git(repo, "config", "--list", "--show-scope", "-z", check=False)
    fields = out.split(b"\0")
    offending = []
    # ``--show-scope -z`` emits ``scope NUL key LF value NUL`` per entry.
    for scope_raw, entry in zip(fields[0::2], fields[1::2]):
        scope = scope_raw.decode("utf-8", "replace")
        key = entry.decode("utf-8", "replace").split("\n", 1)[0]
        if scope != "system" and scope != "global" and _ALTERING_CONFIG.match(key):
            offending.append(f"{scope}:{key}")
    if offending:
        raise StudyError("repository configuration would change the registered diff or blame "
                         f"settings: {', '.join(sorted(offending))}", path=repo)


# ---------------------------------------------------------------------------
# Commits
# ---------------------------------------------------------------------------


@dataclass
class Commit:
    sha: str
    parents: list[str]
    committer_epoch: int
    message: bytes

    @property
    def committer_utc(self) -> datetime:
        return datetime.fromtimestamp(self.committer_epoch, tz=timezone.utc)

    @property
    def message_text(self) -> str:
        return self.message.decode("utf-8", errors="strict")

    @property
    def subject(self) -> str:
        return self.message_text.split("\n", 1)[0]


def _parse_commit(sha: str, raw: bytes) -> Commit:
    header, _, message = raw.partition(b"\n\n")
    parents: list[str] = []
    epoch: int | None = None
    for line in header.split(b"\n"):
        if line.startswith(b"parent "):
            parents.append(line[7:].decode("ascii"))
        elif line.startswith(b"committer "):
            match = re.search(rb" (\d+) [+-]\d{4}$", line)
            if not match:
                raise StudyError(f"unparseable committer line in {sha}")
            epoch = int(match.group(1))
    if epoch is None:
        raise StudyError(f"commit {sha} has no committer line")
    return Commit(sha=sha, parents=parents, committer_epoch=epoch, message=message)


def read_commits(repo: str, shas: Sequence[str]) -> dict[str, Commit]:
    if not shas:
        return {}
    data = git(repo, "cat-file", "--batch", input_bytes=("\n".join(shas) + "\n").encode("ascii"))
    commits: dict[str, Commit] = {}
    pos = 0
    for _ in shas:
        nl = data.index(b"\n", pos)
        header = data[pos:nl].decode("ascii").split()
        if len(header) != 3 or header[1] != "commit":
            raise StudyError(f"not a commit object: {' '.join(header)}", path=repo)
        size = int(header[2])
        body = data[nl + 1:nl + 1 + size]
        commits[header[0]] = _parse_commit(header[0], body)
        pos = nl + 1 + size + 1
    return commits


def first_parent_shas(repo: str, tip: str) -> list[str]:
    out = git(repo, "rev-list", "--first-parent", tip).decode("ascii").split()
    return out


def commit_exists(repo: str, oid: str) -> bool:
    if not re.fullmatch(r"[0-9a-f]{4,64}", oid or ""):
        return False
    return git_ok(repo, "cat-file", "-e", f"{oid}^{{commit}}")


def disambiguate(repo: str, prefix: str) -> list[str]:
    """All object IDs Git resolves for a hex prefix (``rev-parse --disambiguate``)."""
    out = git(repo, "rev-parse", f"--disambiguate={prefix}", check=False)
    return [line for line in out.decode("ascii", "replace").split() if line]


def merge_bases(repo: str, a: str, b: str) -> list[str] | None:
    proc = subprocess.run(["git", "-C", repo, "merge-base", "--all", a, b], capture_output=True,
                          env=git_env(), check=False)
    if proc.returncode not in (0, 1):
        return None
    return proc.stdout.decode("ascii").split()


# ---------------------------------------------------------------------------
# Trees and blobs
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TreeEntry:
    mode: str
    kind: str
    oid: str


def tree_entry(repo: str, commit: str, path: str) -> TreeEntry | None:
    out = git(repo, "ls-tree", "-z", "--full-tree", commit, "--", path)
    for record in out.split(b"\0"):
        if not record:
            continue
        meta, _, name = record.partition(b"\t")
        if name.decode("utf-8", "surrogateescape") != path:
            continue
        mode, kind, oid = meta.decode("ascii").split()
        return TreeEntry(mode, kind, oid)
    return None


def read_blob(repo: str, oid: str) -> bytes:
    return git(repo, "cat-file", "blob", oid)


@dataclass(frozen=True)
class RawChange:
    old_mode: str
    new_mode: str
    old_oid: str
    new_oid: str
    status: str
    path: str


ZERO_OID = "0" * 40


def changed_files(repo: str, parent: str, commit: str) -> list[RawChange]:
    out = git(repo, "diff-tree", "-r", "-z", "--no-renames", "--raw", "--full-index",
              "--no-commit-id", parent, commit)
    fields = out.split(b"\0")
    changes = []
    i = 0
    while i < len(fields) - 1:
        meta = fields[i].decode("ascii")
        if not meta:
            i += 1
            continue
        path = fields[i + 1].decode("utf-8", "surrogateescape")
        old_mode, new_mode, old_oid, new_oid, status = meta.lstrip(":").split()
        changes.append(RawChange(old_mode, new_mode, old_oid, new_oid, status, path))
        i += 2
    return changes


def numstat(repo: str, parent: str, commit: str) -> tuple[int | None, int | None]:
    """Full landed additions and deletions; None when a binary file is involved."""
    out = git(repo, "diff", "--numstat", *_DIFF_FLAGS, parent, commit).decode("utf-8", "replace")
    added = deleted = 0
    for line in out.splitlines():
        a, d, _ = line.split("\t", 2)
        if a == "-" or d == "-":
            return None, None
        added += int(a)
        deleted += int(d)
    return added, deleted


# ---------------------------------------------------------------------------
# Unified diffs
# ---------------------------------------------------------------------------


@dataclass
class DiffLine:
    sign: str  # "-", "+", " "
    content: bytes  # line bytes without the terminating LF
    terminated: bool  # False when followed by "\ No newline at end of file"
    old_no: int | None
    new_no: int | None


@dataclass
class Hunk:
    old_start: int
    old_len: int
    new_start: int
    new_len: int
    lines: list[DiffLine] = field(default_factory=list)


_HUNK = re.compile(rb"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


def parse_hunks(diff: bytes) -> list[Hunk]:
    hunks: list[Hunk] = []
    current: Hunk | None = None
    old_no = new_no = 0
    lines = diff.split(b"\n")
    if lines and lines[-1] == b"":
        lines.pop()
    for raw in lines:
        match = _HUNK.match(raw)
        if match:
            old_start = int(match.group(1))
            old_len = int(match.group(2)) if match.group(2) is not None else 1
            new_start = int(match.group(3))
            new_len = int(match.group(4)) if match.group(4) is not None else 1
            current = Hunk(old_start, old_len, new_start, new_len)
            hunks.append(current)
            old_no = old_start if old_len else old_start + 1
            new_no = new_start if new_len else new_start + 1
            continue
        if current is None:
            continue
        if raw.startswith(b"\\"):
            if current.lines:
                current.lines[-1].terminated = False
            continue
        sign = raw[:1].decode("ascii", "replace")
        content = raw[1:]
        if sign == "-":
            current.lines.append(DiffLine("-", content, True, old_no, None))
            old_no += 1
        elif sign == "+":
            current.lines.append(DiffLine("+", content, True, None, new_no))
            new_no += 1
        elif sign == " ":
            current.lines.append(DiffLine(" ", content, True, old_no, new_no))
            old_no += 1
            new_no += 1
        else:
            raise StudyError(f"unexpected diff body line {raw[:40]!r}")
    return hunks


class BinaryDiffError(StudyError):
    """Git emitted a binary marker instead of line hunks."""


def file_diff(repo: str, old: str, new: str, path: str, context: int) -> list[Hunk]:
    out = git(repo, "diff", f"-U{context}", *_DIFF_FLAGS, old, new, "--", path)
    if b"\nBinary files " in out or out.startswith(b"Binary files "):
        raise BinaryDiffError(f"binary diff for {path}")
    return parse_hunks(out)


def blob_diff(repo: str, old_oid: str | None, new_oid: str | None, context: int) -> list[Hunk]:
    """Diff two blobs (either may be absent) with the registered settings."""
    empty = git(repo, "hash-object", "-t", "blob", "--stdin", input_bytes=b"").decode().strip()
    a = old_oid or empty
    b = new_oid or empty
    if a == b:
        return []
    out = git(repo, "diff", f"-U{context}", *_DIFF_FLAGS, a, b)
    return parse_hunks(out)


# ---------------------------------------------------------------------------
# Blame
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class BlameLine:
    final_line: int
    origin_sha: str
    origin_line: int
    origin_path: str
    content: bytes
    boundary: bool


def blame(repo: str, commit: str, path: str) -> list[BlameLine]:
    out = git(repo, "-c", "core.quotepath=false", "blame", "--line-porcelain", commit, "--", path)
    result: list[BlameLine] = []
    lines = out.split(b"\n")
    i = 0
    while i < len(lines):
        header = lines[i]
        if not header:
            i += 1
            continue
        parts = header.decode("ascii").split()
        sha, origin_line, final_line = parts[0], int(parts[1]), int(parts[2])
        i += 1
        filename = None
        boundary = False
        while not lines[i].startswith(b"\t"):
            key, _, value = lines[i].partition(b" ")
            if key == b"filename":
                filename = value.decode("utf-8", "surrogateescape")
            elif key == b"boundary":
                boundary = True
            i += 1
        content = lines[i][1:]
        i += 1
        if filename is None:
            raise StudyError(f"blame output without filename for {path}@{commit}")
        result.append(BlameLine(final_line, sha, origin_line, filename, content, boundary))
    return result
