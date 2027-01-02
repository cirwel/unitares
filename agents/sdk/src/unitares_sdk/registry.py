"""Read an operator-selected workspace map and verify one study offline."""

from __future__ import annotations

import argparse
from datetime import datetime
import json
import os
from pathlib import Path
import sys
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from . import studies as attempts
from .workspace import Brief, Digest, Text, Workspace, _digest, _open

_MAX_MAP = 512 * 1024
_MAX_RESULT = 128 * 1024
_MAX_ATTEMPTS = 128
_ERRORS = (ValueError, RuntimeError, OSError, OverflowError)


class _Entry(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Link(_Entry):
    kind: Literal["repo", "evidence", "brief", "runs"]
    path: str
    allow_empty: bool = False
    reports: dict[str, Digest | None] = Field(default_factory=dict, max_length=64)

    @model_validator(mode="after")
    def validate_scope(self):
        if self.allow_empty and self.kind != "runs":
            raise ValueError("only run collections can allow zero matches")
        if self.path != ".":
            Brief.relative_files([self.path])
        Brief.relative_files(list(self.reports))
        if self.reports and self.kind not in ("repo", "evidence"):
            raise ValueError("reports belong on repo or evidence links")
        if self.kind == "evidence" and not self.reports:
            raise ValueError("list the approved evidence files")
        return self


class Study(_Entry):
    id: attempts.StudyID
    title: Text = Field(max_length=240)
    links: list[Link] = Field(min_length=1, max_length=32)

    @model_validator(mode="after")
    def distinct_links(self):
        if len({(link.kind, link.path) for link in self.links}) != len(self.links):
            raise ValueError("duplicate link")
        return self


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def _directory(root: Path, path: str) -> Path:
    # Require a stable, trusted tree. Reject symlinks at every member component.
    if path != ".":
        Brief.relative_files([path])
    directory = root
    for part in Path(path).parts:
        directory /= part
        if directory.is_symlink():
            raise ValueError("linked directory")
    if not directory.is_dir():
        raise FileNotFoundError
    return directory


def _reports(root, reports):
    result = {}
    Brief.relative_files(list(reports))
    for name, expected in reports.items():
        try:
            digest = _digest(root, name)
        except FileNotFoundError:
            result[name] = "missing"
        except _ERRORS:
            result[name] = "unavailable"
        else:
            if expected is None:
                result[name] = "unverified"
            else:
                result[name] = "unchanged" if expected == digest else "changed"
    return result


def _attempts(root: Path, study: str):
    """A runs grant covers metadata in the collection, evidence only for this ID."""
    folder = root / attempts.RUNS
    fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        with os.scandir(fd) as entries:
            for i, entry in enumerate(entries):
                if i >= _MAX_ATTEMPTS:
                    raise ValueError("incomplete scan")
                if not entry.name.endswith(".json"):
                    continue
                uid = UUID(entry.name[:-5])
                if entry.name != f"{uid}.json":
                    raise ValueError("unexpected attempt filename")
                record = attempts._load(folder, uid)
                if record.study == study:
                    yield record
    finally:
        os.close(fd)


def _inspect(root: Path, study: Study) -> dict:
    links, runs = [], []
    seen = {}
    review = False
    evidence = False
    for link in study.links:
        item = {"kind": link.kind, "path": link.path}
        links.append(item)
        try:
            member = _directory(root, link.path)
            if link.kind == "brief":
                report = Workspace(member).resume(offline=True)
                saved = report.snapshot
                item.update(
                    saved_at=saved.saved_at.isoformat(),
                    goal=saved.brief.goal,
                    progress=saved.brief.progress,
                    next_action=saved.brief.next_action,
                    checks=report.checks,
                    unchecked_pulls=len(report.pulls),
                )
                review |= report.needs_review
                evidence = True
            elif link.kind == "runs":
                item["matched_attempts"] = 0
                for run in _attempts(member, study.id):
                    item["matched_attempts"] += 1
                    if run.id in seen:
                        previous = seen[run.id]
                        previous.setdefault(
                            "duplicate_paths", [previous["path"]]
                        ).append(link.path)
                        previous["outcome"] = "disputed"
                        previous["checks"] = {}
                        item["error"] = "duplicate attempt ID"
                        review = True
                        continue
                    if len(seen) >= _MAX_ATTEMPTS:
                        raise ValueError("too many selected attempts")
                    checks = _reports(member, run.evidence)
                    runs.append(
                        dict(
                            path=link.path,
                            id=str(run.id),
                            started=run.started.isoformat(),
                            outcome=run.outcome,
                            checks=checks,
                        )
                    )
                    seen[run.id] = runs[-1]
                    review |= run.outcome != "completed" or any(
                        v != "unchanged" for v in checks.values()
                    )
                    evidence |= bool(checks)
                if not item["matched_attempts"] and not link.allow_empty:
                    item["error"] = "no registered attempts for this study"
                    review = True
            elif link.reports:
                item["checks"] = _reports(member, link.reports)
                review |= any(v != "unchanged" for v in item["checks"].values())
                evidence = True
        except _ERRORS:
            item["error"] = "missing, invalid or incomplete link"
            review = True
    runs.sort(
        key=lambda r: (datetime.fromisoformat(r["started"]), r["id"]), reverse=True
    )
    return dict(links=links, runs=runs, needs_review=review or not evidence)


class Registry(_Entry):
    """Versioned map of studies. Loading the map never reads a member directory."""

    version: Literal[1]
    workspace: attempts.StudyID
    studies: list[Study] = Field(min_length=1, max_length=128)

    @field_validator("version", mode="before")
    @classmethod
    def exact_version(cls, value):
        if type(value) is not int:
            raise ValueError("expected integer version")
        return value

    @model_validator(mode="after")
    def distinct_studies(self):
        if len({s.id for s in self.studies}) != len(self.studies):
            raise ValueError("duplicate study ID")
        return self

    @classmethod
    def parse(cls, data: bytes) -> Registry:
        if len(data) > _MAX_MAP:
            raise ValueError("oversized registry")
        return cls.model_validate(
            json.loads(data.decode("utf-8"), object_pairs_hook=_unique)
        )

    @classmethod
    def load(cls, path: Path) -> Registry:
        with _open(path.parent.resolve(strict=True), path.name) as stream:
            return cls.parse(stream.read(_MAX_MAP + 1))

    def find(
        self, query: str = "", *, study: str = "", root: Path | None = None
    ) -> dict:
        """Search labels. Supplying a root grants inspection of one exact study."""
        if root is not None and not study:
            raise ValueError("inspection requires a study ID")
        words = query.casefold().split()
        matches = []
        for entry in self.studies:
            if study and entry.id != study:
                continue
            if all(word in f"{entry.id} {entry.title}".casefold() for word in words):
                matches.append(
                    dict(
                        id=entry.id,
                        title=entry.title,
                        kinds=sorted({link.kind for link in entry.links}),
                    )
                )
                if root is not None:
                    matches[-1].update(_inspect(Workspace(root).root, entry))
        result = dict(
            workspace=self.workspace,
            matches=matches,
            inspected=root is not None and bool(matches),
        )
        if len(json.dumps(result).encode()) > _MAX_RESULT:
            raise ValueError("narrow the registry or query")
        return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("registry", help="trusted JSON file, or - for standard input")
    parser.add_argument("query", nargs="?", default="")
    parser.add_argument("--study", default="", help="exact study ID")
    parser.add_argument(
        "--inspect",
        type=Path,
        metavar="ROOT",
        help="check one study below this trusted directory",
    )
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    try:
        registry = (
            Registry.parse(sys.stdin.buffer.read(_MAX_MAP + 1))
            if args.registry == "-"
            else Registry.load(Path(args.registry))
        )
        result = registry.find(args.query, study=args.study, root=args.inspect)
    except _ERRORS:
        print(
            "Cannot check this registry. Verify the map, scope and limits.",
            file=sys.stderr,
        )
        return 2
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        print(registry.workspace)
        if not result["matches"]:
            print("No matching study in this registry. Coverage is unknown.")
        for match in result["matches"]:
            print(f"{match['id']} · {match['title']} · {', '.join(match['kinds'])}")
            if result["inspected"]:
                print(
                    "  Review needed"
                    if match["needs_review"]
                    else "  Listed evidence checked"
                )
                for link in match["links"]:
                    print(f"  {link['kind']} · {link['path']}", link.get("error", ""))
                    if "progress" in link:
                        print("    Saved progress ·", link["progress"])
                        print("    Saved next step ·", link["next_action"])
                    if link.get("unchecked_pulls"):
                        print("    Unchecked pull requests ·", link["unchecked_pulls"])
                    for name, state in link.get("checks", {}).items():
                        print(f"    {state} · {name}")
                for run in match["runs"]:
                    locations = run.get("duplicate_paths", [run["path"]])
                    print(
                        f"  {run['outcome'] or 'open'} · {run['id']} · {', '.join(locations)}"
                    )
                    for name, state in run["checks"].items():
                        print(f"    {state} · {name}")
    return int(
        not result["matches"] or any(m.get("needs_review") for m in result["matches"])
    )


if __name__ == "__main__":
    sys.exit(main())
