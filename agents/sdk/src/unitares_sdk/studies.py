"""Record attempts and inspect explicitly selected local workspaces offline."""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Literal
from uuid import UUID, uuid4

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    model_validator,
)

from .workspace import MAX_BYTES, RECORD, Brief, Digest, Workspace, _digest, _open

RUNS = ".unitares-runs"
StudyID = Annotated[
    str, StringConstraints(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,127}$")
]
Outcome = Literal["completed", "failed", "interrupted"]


class Attempt(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: Literal[1]
    study: StudyID
    id: UUID
    started: AwareDatetime
    finished: AwareDatetime | None = None
    outcome: Outcome | None = None
    evidence: dict[str, Digest] = Field(default_factory=dict, max_length=64)

    @model_validator(mode="after")
    def check(self):
        if (self.finished is None) != (self.outcome is None):
            raise ValueError("incomplete outcome")
        if self.evidence and self.finished is None:
            raise ValueError("unfinished attempt has results")
        if self.outcome == "completed" and not self.evidence:
            raise ValueError("completed attempts require evidence")
        _paths(list(self.evidence))
        return self


def _paths(paths: list[str]) -> list[str]:
    if len(paths) > 64 or any(p.split("/")[0].casefold() == RUNS for p in paths):
        raise ValueError("use at most 64 evidence files outside the attempt directory")
    return Brief.relative_files(paths)


def _load(folder: Path, uid: UUID) -> Attempt:
    with _open(folder, f"{uid}.json") as stream:
        data = stream.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise ValueError("oversized attempt")
    attempt = Attempt.model_validate_json(data)
    if attempt.id != uid:
        raise ValueError("attempt ID differs from filename")
    return attempt


def _save(root: Path, record: Attempt, *, initial: bool) -> Attempt:
    import fcntl

    folder = root / RUNS
    if initial:
        folder.mkdir(mode=0o700, exist_ok=True)
    lock = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)
        target = folder / f"{record.id}.json"
        if initial:
            if os.path.lexists(target):
                raise ValueError("attempt exists")
        else:
            prior = _load(folder, record.id)
            if prior != record.model_copy(
                update={"finished": None, "outcome": None, "evidence": {}}
            ):
                raise ValueError("attempt changed or already finished")
        data = record.model_dump_json(indent=2).encode()
        if len(data) > MAX_BYTES:
            raise ValueError("oversized attempt")
        with tempfile.NamedTemporaryFile(dir=folder, delete_on_close=False) as tmp:
            tmp.write(data)
            tmp.flush()
            os.fsync(tmp.fileno())
            tmp.close()
            os.replace(tmp.name, target)
        os.fsync(lock)
        return record
    finally:
        os.close(lock)


def start(root: str | Path, study: str) -> Attempt:
    """Persist a fresh attempt before invoking a runner."""
    directory = Workspace(root).root
    record = Attempt(version=1, study=study, id=uuid4(), started=datetime.now(UTC))
    return _save(directory, record, initial=True)


def finish(root: str | Path, uid: UUID, outcome: Outcome, *files: str) -> Attempt:
    """Close one open attempt. A retry always gets a new ID."""
    directory = Workspace(root).root
    prior = _load(directory / RUNS, UUID(str(uid)))
    if prior.finished:
        raise ValueError("attempt already finished")
    record = Attempt(
        version=1,
        study=prior.study,
        id=prior.id,
        started=prior.started,
        finished=datetime.now(UTC),
        outcome=outcome,
        evidence={p: _digest(directory, p) for p in _paths(list(files))},
    )
    return _save(directory, record, initial=False)


@contextmanager
def track(root: str | Path, study: str, *files: str):
    """Wrap a Python runner. Completion requires a separately saved report."""
    directory = Workspace(root).root
    if not _paths(list(files)):
        raise ValueError("provide a report path")
    for path in files:
        try:
            with _open(directory, path):
                raise ValueError("track requires fresh output paths")
        except FileNotFoundError:
            pass
    attempt = start(directory, study)
    try:
        yield attempt
    except BaseException as exc:
        try:
            finish(
                directory,
                attempt.id,
                "failed" if isinstance(exc, Exception) else "interrupted",
            )
        except (OSError, ValueError, RuntimeError):
            exc.add_note(f"Check outcome for attempt {attempt.id}. Recording failed.")
        raise
    else:
        finish(directory, attempt.id, "completed", *files)


def overview(root: str | Path) -> dict:
    """Check selected evidence. Never contact GitHub or run project code."""
    workspace = Workspace(root)
    try:
        (workspace.root / RECORD).lstat()
    except FileNotFoundError:
        brief = None
    else:
        brief = workspace.resume(offline=True).as_json()
    folder = workspace.root / RUNS
    runs = []
    try:
        fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except FileNotFoundError:
        pass
    else:
        try:
            names = os.listdir(fd)
        finally:
            os.close(fd)
        for name in names:
            if not name.endswith(".json"):
                continue
            uid = UUID(name[:-5])
            if name != f"{uid}.json":
                raise ValueError("unexpected attempt filename")
            run = _load(folder, uid)
            checks = {}
            for path, expected in run.evidence.items():
                try:
                    checks[path] = (
                        "unchanged"
                        if _digest(workspace.root, path) == expected
                        else "changed"
                    )
                except FileNotFoundError:
                    checks[path] = "missing"
                except (OSError, ValueError):
                    checks[path] = "unavailable"
            runs.append({**run.model_dump(mode="json"), "checks": checks})
    runs.sort(key=lambda r: datetime.fromisoformat(r["started"]), reverse=True)
    review = any(
        r["outcome"] != "completed"
        or any(state != "unchanged" for state in r["checks"].values())
        for r in runs
    )
    return dict(
        root=str(workspace.root),
        brief=brief,
        runs=runs,
        needs_review=review or (brief["needs_review"] if brief else not runs),
    )


def _render(row: dict) -> str:
    lines = [f"{row['root']}  [{'review' if row['needs_review'] else 'checked'}]"]
    if "error" in row:
        return lines[0] + " " + row["error"]
    if row["brief"]:
        report = row["brief"]
        brief = report["snapshot"]["brief"]
        lines.extend([brief["goal"], "Saved next step: " + brief["next_action"]])
        lines.extend(
            f"  {state} {p}"
            for p, state in report["checks"].items()
            if state != "unchanged"
        )
        lines.extend(f"  unchecked {url}" for url in report.get("pulls", {}))
    else:
        lines.append("No brief")
    for run in row["runs"]:
        lines.append(
            f"{run['started']}  {run['study']}  {run['id']}  {run['outcome'] or 'open'}"
        )
        lines.extend(f"  {state} {p}" for p, state in run["checks"].items())
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(required=True, dest="command")
    begin = commands.add_parser("start", help="print a fresh attempt ID")
    begin.add_argument("root")
    begin.add_argument("study")
    end = commands.add_parser(
        "finish", help="record outcome with relative evidence paths"
    )
    end.add_argument("root")
    end.add_argument("id", type=UUID)
    end.add_argument("outcome", choices=["completed", "failed", "interrupted"])
    end.add_argument("files", nargs="*")
    show = commands.add_parser(
        "show", help="check briefs and recorded attempts offline"
    )
    show.add_argument("roots", nargs="+")
    for cmd in (begin, end, show):
        cmd.add_argument("--json", action="store_true")
    args = parser.parse_args()
    errors = (OSError, ValueError, RuntimeError)
    if args.command == "show":
        rows = []
        seen = set()
        for path in args.roots:
            try:
                root = Workspace(path).root
                if root in seen:
                    continue
                seen.add(root)
                rows.append(overview(root))
            except errors:
                rows.append(
                    dict(
                        root=path,
                        needs_review=True,
                        error="Cannot verify workspace or records",
                    )
                )
        print(
            json.dumps(rows, indent=2) if args.json else "\n\n".join(map(_render, rows))
        )
        return (
            2
            if any("error" in r for r in rows)
            else int(any(r["needs_review"] for r in rows))
        )
    try:
        result = (
            start(args.root, args.study)
            if args.command == "start"
            else finish(args.root, args.id, args.outcome, *args.files)
        )
    except errors as exc:
        print(
            f"Cannot record attempt ({type(exc).__name__}). Check arguments, evidence and saved state before retrying.",
            file=sys.stderr,
        )
        return 2
    print(result.model_dump_json() if args.json else str(result.id))
    return 0


if __name__ == "__main__":
    sys.exit(main())
