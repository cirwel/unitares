"""Local, source-linked handoffs for a trusted POSIX project directory."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import stat
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Annotated, Literal
from uuid import UUID, uuid4

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    ValidationError,
    field_validator,
)

MAX_BYTES = 2**21
RECORD = ".unitares-brief.json"


def _one_line(value: str) -> str:
    if not value.isprintable():
        raise ValueError("use plain single-line text")
    return value


Text = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=2000),
    AfterValidator(_one_line),
]
Digest = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]


class Brief(BaseModel):
    """Context supplied by the project owner or their agent."""

    model_config = ConfigDict(extra="forbid")
    goal: Text
    progress: Text
    decisions: list[Text] = Field(default_factory=list, max_length=12)
    questions: list[Text] = Field(default_factory=list, max_length=12)
    next_action: Text
    sources: list[str] = Field(min_length=1, max_length=64)

    @field_validator("sources")
    @classmethod
    def relative_files(cls, paths: list[str]) -> list[str]:
        for path in paths:
            if (
                not path.isprintable()
                or len(path) > 4096
                or "\\" in path
                or path.casefold() == RECORD
                or any(part in ("", ".", "..") for part in path.split("/"))
            ):
                raise ValueError("use project-relative source paths")
        if len(set(paths)) != len(paths):
            raise ValueError("duplicate source")
        return paths


class Snapshot(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: Literal[1]
    revision: UUID
    saved_at: datetime
    brief: Brief
    hashes: dict[str, Digest]


class Report(BaseModel):
    snapshot: Snapshot
    checks: dict[str, Literal["unchanged", "changed", "missing", "unavailable"]]

    @property
    def needs_review(self) -> bool:
        return any(value != "unchanged" for value in self.checks.values())

    def render(self) -> str:
        s = self.snapshot
        b = s.brief
        lines = [
            "REVIEW SOURCES BEFORE CONTINUING"
            if self.needs_review
            else "Recorded sources unchanged",
            f"Saved {s.saved_at.isoformat()}  Revision {s.revision}",
            "Historical context only. Verify decisions and permissions before acting.",
            *(f"[{value}] {path}" for path, value in self.checks.items()),
            f"Goal: {b.goal}",
            f"Progress: {b.progress}",
            *(f"Decision: {item}" for item in b.decisions),
            *(f"Open question: {item}" for item in b.questions),
            f"Proposed next step: {b.next_action}",
        ]
        return "\n".join(lines)


def _open(root: Path, name: str):
    # Walk one component per descriptor. Never follow a symlink or block on a FIFO.
    directory = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    parent = os.open(root, directory)
    try:
        *parts, leaf = name.split("/")
        for part in parts:
            child = os.open(part, directory, dir_fd=parent)
            os.close(parent)
            parent = child
        fd = os.open(leaf, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
    finally:
        os.close(parent)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise ValueError("expected a regular file")
    return os.fdopen(fd, "rb")


def _digest(root: Path, name: str) -> str:
    with _open(root, name) as source:
        before = os.fstat(source.fileno())
        digest = hashlib.file_digest(source, "sha256").hexdigest()
        # Editors may replace the pathname while the original fd stays valid.
        with _open(root, name) as current:
            after = os.fstat(current.fileno())
        if (
            not os.path.samestat(before, after)
            or before.st_size != after.st_size
            or before.st_mtime_ns != after.st_mtime_ns
            or before.st_ctime_ns != after.st_ctime_ns
        ):
            raise ValueError("source changed during verification")
        return digest


class Workspace:
    def __init__(self, root: str | Path):
        if os.name != "posix":
            raise RuntimeError("workspace handoffs require POSIX")
        self.root = Path(root).resolve(strict=True)
        if not self.root.is_dir():
            raise NotADirectoryError(self.root)

    def _read(self) -> Snapshot:
        with _open(self.root, RECORD) as stream:
            data = stream.read(MAX_BYTES + 1)
            if len(data) > MAX_BYTES:
                raise ValueError("oversized record")
            snapshot = Snapshot.model_validate_json(data)
        if set(snapshot.hashes) != set(snapshot.brief.sources):
            raise ValueError("incomplete source manifest")
        return snapshot

    def save(self, brief: Brief, *, expected: UUID | None = None) -> Snapshot:
        """Save a complete replacement after reviewing the current revision."""
        import fcntl

        brief = Brief.model_validate(brief.model_dump())
        # Serialize cooperating writers without a persistent lock file.
        lock = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                current = self._read().revision
            except FileNotFoundError:
                current = None
            if current != expected:
                raise ValueError("revision conflict, resume and reconcile first")
            snapshot = Snapshot(
                version=1,
                revision=uuid4(),
                saved_at=datetime.now(timezone.utc),
                brief=brief,
                hashes={p: _digest(self.root, p) for p in brief.sources},
            )
            data = snapshot.model_dump_json(indent=2).encode()
            if len(data) > MAX_BYTES:
                raise ValueError("oversized record")
            with tempfile.NamedTemporaryFile(
                dir=self.root, prefix=RECORD + ".", delete_on_close=False
            ) as tmp:
                tmp.write(data)
                tmp.flush()
                os.fsync(tmp.fileno())
                tmp.close()
                os.replace(tmp.name, self.root / RECORD)
            try:
                os.fsync(lock)
            except OSError as exc:
                raise OSError(
                    "brief replaced but directory sync failed, resume before retrying"
                ) from exc
            return snapshot
        finally:
            os.close(lock)

    def resume(self) -> Report:
        """Check every source without advancing the saved baseline."""
        snapshot = self._read()
        report = Report(snapshot=snapshot, checks={})
        for path, expected in snapshot.hashes.items():
            try:
                actual = _digest(self.root, path)
            except FileNotFoundError:
                report.checks[path] = "missing"
            except (OSError, ValueError):
                report.checks[path] = "unavailable"
            else:
                report.checks[path] = "unchanged" if actual == expected else "changed"
        if self._read().revision != snapshot.revision:
            raise ValueError("brief replaced during verification, resume again")
        return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path, help="trusted project directory")
    commands = parser.add_subparsers(required=True, dest="command")
    save = commands.add_parser("save", help="read a complete Brief as JSON from stdin")
    save.add_argument(
        "--expected", type=UUID, help="required revision when replacing a brief"
    )
    commands.add_parser("resume").add_argument("--json", action="store_true")
    args = parser.parse_args()
    try:
        workspace = Workspace(args.root)
        if args.command == "save":
            data = sys.stdin.buffer.read(MAX_BYTES + 1)
            if len(data) > MAX_BYTES:
                raise ValueError("oversized input")
            brief = Brief.model_validate_json(data)
            print(workspace.save(brief, expected=args.expected).revision)
            return 0
        # A dangling link or a record lost mid-check is an error, not a first run.
        try:
            (workspace.root / RECORD).lstat()
        except FileNotFoundError:
            print(
                json.dumps({"status": "no_record"}) if args.json else "No saved brief"
            )
            return 3
        report = workspace.resume()
        if args.json:
            print(
                json.dumps(
                    {
                        **report.model_dump(mode="json"),
                        "needs_review": report.needs_review,
                    }
                )
            )
        else:
            print(report.render())
        return 1 if report.needs_review else 0
    except ValidationError as exc:
        for error in exc.errors(include_input=False, include_url=False):
            print(error["loc"], error["type"], file=sys.stderr)
    except (ValueError, RuntimeError, OSError) as exc:
        print(exc, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
