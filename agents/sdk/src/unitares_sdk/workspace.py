"""Local, source-linked handoffs for a trusted POSIX project directory."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import stat
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Annotated, Any, Literal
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
PULL_API = "https://api.github.com/repos/{}/{}/pulls/{}"
PULL_BYTES = 2**20
PULL_SECONDS = 30.0  # for every pull request in one save or resume
_PULL = re.compile(
    r"https://github\.com/([A-Za-z0-9]+(?:-[A-Za-z0-9]+)*)"
    r"/([A-Za-z0-9._-]{1,100})/pull/([1-9][0-9]{0,9})"
)
_MENTION = re.compile(r"https://github\.com/[^/\s]+/[^/\s]+/pull/[0-9]+")
_TRANSPORT: Any = None  # tests substitute an httpx transport

Reason = Literal[
    "offline",
    "proxy",
    "certificates",
    "moved",
    "not_found",
    "rate_limited",
    "timeout",
    "network",
    "bad_response",
]
REASONS: dict[str, str] = {
    "offline": "not checked, offline",
    "proxy": "proxy setting unusable",
    "certificates": "certificate setting unusable",
    "moved": "repository moved, update the URL",
    "not_found": "not found or private",
    "rate_limited": "GitHub rate limit reached",
    "timeout": "timed out",
    "network": "network error",
    "bad_response": "unexpected response",
}


def _one_line(value: str) -> str:
    if not value.isprintable():
        raise ValueError("use plain single-line text")
    return value


def _pull_url(value: str) -> str:
    match = _PULL.fullmatch(value)
    if not match or len(match[1]) > 39 or match[2] in (".", ".."):
        raise ValueError("use https://github.com/OWNER/REPO/pull/NUMBER")
    return value


Text = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=2000),
    AfterValidator(_one_line),
]
Digest = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
Commit = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{40}$")]
PullURL = Annotated[str, AfterValidator(_pull_url)]


class Brief(BaseModel):
    """Context supplied by the project owner or their agent."""

    model_config = ConfigDict(extra="forbid")
    goal: Text
    progress: Text
    decisions: list[Text] = Field(default_factory=list, max_length=12)
    questions: list[Text] = Field(default_factory=list, max_length=12)
    next_action: Text
    sources: list[str] = Field(min_length=1, max_length=64)
    # Public GitHub pull requests the brief depends on. Save and resume read
    # their state from GitHub, so a merge or new push is reported.
    pull_requests: list[PullURL] = Field(default_factory=list, max_length=8)

    @field_validator("pull_requests")
    @classmethod
    def distinct_pulls(cls, urls: list[str]) -> list[str]:
        # GitHub owner and repository names ignore case.
        if len({url.casefold() for url in urls}) != len(urls):
            raise ValueError("duplicate pull request")
        return urls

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


class PullState(BaseModel):
    """What GitHub reported for one pull request."""

    model_config = ConfigDict(extra="forbid")
    state: Literal["open", "closed", "merged"]
    draft: bool
    head: Commit

    def describe(self) -> str:
        return f"{'draft ' if self.draft else ''}{self.state} at {self.head[:12]}"


class PullCheck(BaseModel):
    # unverified: GitHub could not report it at save, so there is no baseline.
    status: Literal["unchanged", "changed", "unverified", "unavailable"]
    now: PullState | None = None
    reason: Reason | None = None


class Snapshot(BaseModel):
    model_config = ConfigDict(extra="forbid")
    # Each record uses the lowest version that can represent it, so older
    # readers keep working on records that need nothing newer. Version 2 adds
    # pull requests.
    version: Literal[1, 2]
    revision: UUID
    saved_at: datetime
    brief: Brief
    hashes: dict[str, Digest]
    # None records a pull request GitHub could not report at save.
    pulls: dict[str, PullState | None] = Field(default_factory=dict)


_V1_ONLY: Any = {"pulls": True, "brief": {"pull_requests": True}}


class Report(BaseModel):
    snapshot: Snapshot
    checks: dict[str, Literal["unchanged", "changed", "missing", "unavailable"]]
    pulls: dict[str, PullCheck] = Field(default_factory=dict)

    @property
    def needs_review(self) -> bool:
        return any(value != "unchanged" for value in self.checks.values()) or any(
            check.status != "unchanged" for check in self.pulls.values()
        )

    def as_json(self) -> dict[str, Any]:
        # Keep the version 1 report shape for records without pull requests.
        if self.snapshot.version == 1:
            exclude = {"pulls": True, "snapshot": _V1_ONLY}
        else:
            exclude = None
        return {
            **self.model_dump(mode="json", exclude=exclude),
            "needs_review": self.needs_review,
        }

    def _pull_line(self, url: str, check: PullCheck) -> str:
        saved = self.snapshot.pulls[url]
        before = saved.describe() if saved else "unknown at save"
        if check.status == "unavailable":
            detail = f"{REASONS[check.reason or 'network']}, saved {before}"
        elif check.status == "unverified" and check.now:
            detail = f"{before}, now {check.now.describe()}"
        elif check.status == "changed" and check.now:
            detail = f"{before} -> {check.now.describe()}"
        else:
            detail = check.now.describe() if check.now else before
        return f"[{check.status}] {url} {detail}"

    def render(self) -> str:
        s = self.snapshot
        b = s.brief
        lines = [
            "REVIEW SOURCES BEFORE CONTINUING"
            if self.needs_review
            else "Recorded sources unchanged",
            f"Saved {s.saved_at.isoformat()}  Revision {s.revision}",
            "Historical context only. Only the listed sources were checked."
            " Verify decisions and permissions before acting.",
            *(f"[{value}] {path}" for path, value in self.checks.items()),
            *(self._pull_line(url, check) for url, check in self.pulls.items()),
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


class PullError(Exception):
    def __init__(self, reason: Reason):
        super().__init__(REASONS[reason])
        self.reason: Reason = reason


class _Head(BaseModel):
    model_config = ConfigDict(strict=True)
    sha: Commit


class _GitHubPull(BaseModel):
    """The fields used from GitHub's pull request response, typed strictly."""

    model_config = ConfigDict(strict=True)
    number: int
    state: Literal["open", "closed"]
    merged: bool
    draft: bool
    head: _Head


def _read_pull(client: Any, url: str, deadline: float) -> PullState:
    import httpx

    match = _PULL.fullmatch(url)
    if not match:
        raise PullError("bad_response")
    owner, repo, number = match.groups()
    if time.monotonic() >= deadline:
        raise PullError("timeout")
    body = bytearray()
    try:
        with client.stream("GET", PULL_API.format(owner, repo, number)) as response:
            code = response.status_code
            if 300 <= code < 400:
                raise PullError("moved")
            if code == 404:
                raise PullError("not_found")
            if code == 429 or (
                code == 403
                and (
                    response.headers.get("x-ratelimit-remaining") == "0"
                    or "retry-after" in response.headers
                )
            ):
                raise PullError("rate_limited")
            if code != 200:
                raise PullError("bad_response")
            for chunk in response.iter_bytes():
                body += chunk
                if len(body) > PULL_BYTES:
                    raise PullError("bad_response")
                if time.monotonic() >= deadline:
                    raise PullError("timeout")
    except httpx.TimeoutException as exc:
        raise PullError("timeout") from exc
    except (httpx.HTTPError, httpx.InvalidURL) as exc:
        raise PullError("network") from exc
    try:
        pull = _GitHubPull.model_validate_json(bytes(body))
    except ValidationError as exc:
        raise PullError("bad_response") from exc
    if pull.number != int(number) or (pull.merged and pull.state != "closed"):
        raise PullError("bad_response")
    return PullState(
        state="merged" if pull.merged else pull.state,
        draft=pull.draft,
        head=pull.head.sha,
    )


def _read_pulls(
    urls: list[str], *, offline: bool = False
) -> dict[str, PullState | PullError]:
    """Ask GitHub's public API, without credentials or redirects."""
    if offline or not urls:
        return {url: PullError("offline") for url in urls}
    import httpx

    deadline = time.monotonic() + PULL_SECONDS
    results: dict[str, PullState | PullError] = {}
    try:
        client = httpx.Client(
            transport=_TRANSPORT,
            # The environment's proxy and certificate settings apply, since
            # agent sandboxes often reach GitHub only through a proxy. httpx
            # sends no credentials it is not given (it reads .netrc only
            # through NetRCAuth).
            follow_redirects=False,
            timeout=5.0,
            headers={
                "Accept": "application/vnd.github+json",
                "User-Agent": "unitares-sdk-workspace",
                "X-GitHub-Api-Version": "2022-11-28",
            },
        )
    except OSError:
        # SSL_CERT_FILE or SSL_CERT_DIR names a missing or invalid bundle.
        return {url: PullError("certificates") for url in urls}
    except (ImportError, ValueError, httpx.InvalidURL):
        # For example a SOCKS proxy without socksio, or a malformed proxy URL.
        return {url: PullError("proxy") for url in urls}
    with client:
        for url in urls:
            try:
                results[url] = _read_pull(client, url, deadline)
            except PullError as exc:
                results[url] = exc
    return results


def _unlisted_pulls(brief: Brief) -> list[str]:
    """Pull request URLs the brief's text mentions but does not list."""
    listed = {url.casefold() for url in brief.pull_requests}
    text = [brief.goal, brief.progress, *brief.decisions, *brief.questions]
    found = _MENTION.findall(" ".join([*text, brief.next_action]))
    return [url for url in dict.fromkeys(found) if url.casefold() not in listed]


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
        if set(snapshot.hashes) != set(snapshot.brief.sources) or set(
            snapshot.pulls
        ) != set(snapshot.brief.pull_requests):
            raise ValueError("incomplete source manifest")
        if snapshot.version == 1 and snapshot.brief.pull_requests:
            raise ValueError("pull requests need a version 2 record")
        return snapshot

    def _check_revision(self, expected: UUID | None) -> None:
        try:
            current = self._read().revision
        except FileNotFoundError:
            current = None
        if current != expected:
            raise ValueError("revision conflict, resume and reconcile first")

    def save(
        self, brief: Brief, *, expected: UUID | None = None, offline: bool = False
    ) -> Snapshot:
        """Save a complete replacement after reviewing the current revision.

        A pull request GitHub cannot report now is saved as unknown, and the
        next resume flags it. One that moved or cannot be found is refused.
        """
        import fcntl

        brief = Brief.model_validate(brief.model_dump())
        # Spend no request on a save that is already stale. The check under
        # the lock below decides.
        self._check_revision(expected)
        pulls: dict[str, PullState | None] = {}
        for url, result in _read_pulls(brief.pull_requests, offline=offline).items():
            if isinstance(result, PullError) and result.reason in (
                "moved",
                "not_found",
            ):
                raise ValueError(f"cannot check {url}: {result}")
            pulls[url] = None if isinstance(result, PullError) else result
        # Serialize cooperating writers without a persistent lock file.
        lock = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self._check_revision(expected)
            snapshot = Snapshot(
                version=2 if pulls else 1,
                revision=uuid4(),
                saved_at=datetime.now(timezone.utc),
                brief=brief,
                hashes={p: _digest(self.root, p) for p in brief.sources},
                pulls=pulls,
            )
            data = snapshot.model_dump_json(
                indent=2, exclude=None if pulls else _V1_ONLY
            ).encode()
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

    def resume(self, *, offline: bool = False) -> Report:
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
        urls = snapshot.brief.pull_requests
        for url, result in _read_pulls(urls, offline=offline).items():
            if isinstance(result, PullError):
                report.pulls[url] = PullCheck(
                    status="unavailable", reason=result.reason
                )
            else:
                saved = snapshot.pulls[url]
                status = (
                    "unverified"
                    if saved is None
                    else "unchanged"
                    if result == saved
                    else "changed"
                )
                report.pulls[url] = PullCheck(status=status, now=result)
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
    resume = commands.add_parser("resume")
    resume.add_argument("--json", action="store_true")
    for command in (save, resume):
        command.add_argument(
            "--offline",
            action="store_true",
            help="do not contact GitHub; listed pull requests stay unchecked",
        )
    args = parser.parse_args()
    try:
        workspace = Workspace(args.root)
        if args.command == "save":
            data = sys.stdin.buffer.read(MAX_BYTES + 1)
            if len(data) > MAX_BYTES:
                raise ValueError("oversized input")
            brief = Brief.model_validate_json(data)
            snapshot = workspace.save(
                brief, expected=args.expected, offline=args.offline
            )
            print(snapshot.revision)
            for url, state in snapshot.pulls.items():
                if state is None:
                    print(
                        f"Saved {url} as unknown, resume will flag it", file=sys.stderr
                    )
            for url in _unlisted_pulls(brief):
                print(f"Not checked: {url} is not in pull_requests", file=sys.stderr)
            return 0
        # A dangling link or a record lost mid-check is an error, not a first run.
        try:
            (workspace.root / RECORD).lstat()
        except FileNotFoundError:
            print(
                json.dumps({"status": "no_record"}) if args.json else "No saved brief"
            )
            return 3
        report = workspace.resume(offline=args.offline)
        if args.json:
            print(json.dumps(report.as_json()))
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
