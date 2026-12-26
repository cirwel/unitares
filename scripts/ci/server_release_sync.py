#!/usr/bin/env python3
"""Report whether the server's source, release, and publication surfaces agree.

This is a scheduled reporter, not a pull-request gate. Releasing, verifying,
promoting, and merging a maintenance tag back are separate acts, and any
one of them may lag the others on purpose. A lag must not become invisible:
the weekly workflow turns every disagreement into one deduplicated issue and
closes that issue once the surfaces converge.

Each surface is read from its own authority:

* source intent: ``VERSION``, and when it was last set on this checkout;
* verified publication: ``PUBLISHED_VERSION``;
* release trigger: the local ``v*`` tag set, and its ancestry on this checkout;
* release page: the GitHub releases API;
* installable artifact: the GHCR manifest digests of ``latest`` and each tag.

Usage:
    python3 scripts/ci/server_release_sync.py
    python3 scripts/ci/server_release_sync.py --json
"""

from __future__ import annotations

import argparse
import json
import os
import re
import ssl
import subprocess
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
REPOSITORY = "cirwel/unitares"
SERVER_TAG = re.compile(r"v(\d+)\.(\d+)\.(\d+)")
RELEASE_BY_TAG = f"https://api.github.com/repos/{REPOSITORY}/releases/tags/{{tag}}"
RELEASE_LATEST = f"https://api.github.com/repos/{REPOSITORY}/releases/latest"
GHCR_TOKEN = f"https://ghcr.io/token?scope=repository:{REPOSITORY}:pull&service=ghcr.io"
GHCR_MANIFEST = f"https://ghcr.io/v2/{REPOSITORY}/manifests/{{ref}}"
PYPI_PROJECT = "https://pypi.org/pypi/unitares/json"
# The first release that publish-server-pypi.yml publishes. Earlier ones were
# distributed as governance-mcp and never reached PyPI.
FIRST_ON_PYPI = "5.1.0"
# RELEASE_PROCESS.md step 5 tags the merged release commit immediately. A
# VERSION that has led every tag for longer than this is a release prepared on
# master and never tagged, not one still being cut (v4.0.0 sat that way from
# 2026-11-06 to 2026-11-21 while this report said "synced").
UNTAGGED_GRACE = timedelta(days=2)
MANIFEST_TYPES = ", ".join(
    (
        "application/vnd.oci.image.index.v1+json",
        "application/vnd.docker.distribution.manifest.list.v2+json",
        "application/vnd.oci.image.manifest.v1+json",
        "application/vnd.docker.distribution.manifest.v2+json",
    )
)


def _key(version: str) -> tuple[int, int, int]:
    match = SERVER_TAG.fullmatch(f"v{version}")
    if match is None:
        raise ValueError(f"not a server version: {version!r}")
    return (int(match.group(1)), int(match.group(2)), int(match.group(3)))


def _read_version(root: Path, name: str) -> str:
    return (root / name).read_text(encoding="utf-8").strip()


def _git(root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(root), *args], capture_output=True, text=True, check=False
    )


def tagged_versions(root: Path = REPO_ROOT) -> set[str]:
    result = _git(root, "for-each-ref", "--format=%(refname:short)", "refs/tags/v*")
    result.check_returncode()
    return {
        tag[1:] for tag in result.stdout.splitlines() if SERVER_TAG.fullmatch(tag)
    }


def tag_on_head(root: Path, version: str) -> bool:
    return _git(root, "merge-base", "--is-ancestor", f"v{version}", "HEAD").returncode == 0


def source_untagged_for(
    root: Path, now: datetime | None = None
) -> tuple[timedelta | None, str | None]:
    """How long ago the commit that last set ``VERSION`` landed, and its sha.

    ``(None, None)`` when the checkout cannot date it; the caller must not
    read that as "just set".
    """
    result = _git(root, "log", "-1", "--format=%H %cI", "--", "VERSION")
    if result.returncode != 0 or not result.stdout.strip():
        return None, None
    sha, stamp = result.stdout.split()
    try:
        landed = datetime.fromisoformat(stamp)
    except ValueError:
        return None, sha
    return (now or datetime.now(timezone.utc)) - landed, sha


def _ssl_context() -> ssl.SSLContext:
    # The system Python on macOS may not be wired to the Keychain CA bundle.
    try:
        import certifi
    except ImportError:  # pragma: no cover - GitHub's OS trust store is enough
        return ssl.create_default_context()
    return ssl.create_default_context(cafile=certifi.where())


def released_versions(versions: set[str]) -> set[str]:
    """The given versions that have a published (non-draft) GitHub release page.

    Each tag is looked up directly rather than read from a paginated listing,
    so an old PUBLISHED_VERSION cannot fall off the first page.
    """
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "unitares-server-release-sync/1",
    }
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    context = _ssl_context()
    released: set[str] = set()
    for version in sorted(versions):
        request = urllib.request.Request(RELEASE_BY_TAG.format(tag=f"v{version}"), headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=30, context=context) as response:
                payload = json.load(response)
        except urllib.error.HTTPError as exc:
            if exc.code != 404:
                raise
            continue
        if not payload.get("draft"):
            released.add(version)
    return released


def pypi_versions() -> set[str]:
    """The versions PyPI holds for `unitares`; none before its first upload."""
    request = urllib.request.Request(PYPI_PROJECT, headers={"User-Agent": "unitares-server-release-sync/1"})
    try:
        with urllib.request.urlopen(request, timeout=30, context=_ssl_context()) as response:
            return set(json.load(response).get("releases", {}))
    except urllib.error.HTTPError as exc:
        if exc.code != 404:
            raise
        return set()


def latest_release_tag() -> str | None:
    """Tag of the release GitHub badges "Latest"; None when there is none.

    Visitors read this badge on the repository page, so it must follow the
    verified PUBLISHED_VERSION (it once sat on v3.6.0 for two releases).
    """
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "unitares-server-release-sync/1",
    }
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(RELEASE_LATEST, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=30, context=_ssl_context()) as response:
            return json.load(response).get("tag_name")
    except urllib.error.HTTPError as exc:
        if exc.code != 404:
            raise
        return None


def image_digests(refs: list[str]) -> dict[str, str | None]:
    """Anonymous GHCR digest per ref; ``None`` when the ref does not exist."""
    context = _ssl_context()
    with urllib.request.urlopen(GHCR_TOKEN, timeout=30, context=context) as response:
        token = json.load(response)["token"]
    digests: dict[str, str | None] = {}
    for ref in refs:
        request = urllib.request.Request(
            GHCR_MANIFEST.format(ref=ref),
            method="HEAD",
            headers={"Authorization": f"Bearer {token}", "Accept": MANIFEST_TYPES},
        )
        try:
            with urllib.request.urlopen(request, timeout=30, context=context) as response:
                digest = response.headers.get("Docker-Content-Digest")
                if not digest:
                    raise ValueError(f"GHCR returned no digest for {ref}")
                digests[ref] = digest
        except urllib.error.HTTPError as exc:
            if exc.code != 404:
                raise
            digests[ref] = None
    return digests


def assess(
    *,
    source: str,
    published: str,
    tagged: set[str],
    on_head: set[str],
    released: set[str],
    digests: dict[str, str | None],
    source_age: timedelta | None = None,
    source_age_read: bool = False,
    source_commit: str | None = None,
    latest_release: str | None = None,
    latest_release_read: bool = False,
    on_pypi: set[str] | None = None,
) -> dict[str, Any]:
    """Return every disagreement; never collapse an unread surface to clean.

    ``source_age`` is how long ``VERSION`` has held its value on this checkout.
    A caller that read it passes ``source_age_read=True``; an unreadable age
    then counts as past the grace window rather than as freshly set.
    """
    issues: list[dict[str, str]] = []
    newest = max(tagged, key=_key) if tagged else None

    if source_age_read and source not in tagged and (
        newest is None or _key(source) > _key(newest)
    ):
        if source_age is None or source_age > UNTAGGED_GRACE:
            commit = source_commit or "<release-commit-sha>"
            next_cmd = (
                f'git tag -s v{source} {commit} -m "UNITARES v{source}" && '
                f"unitares-github -- git push origin v{source}"
            )
            held = (
                f"for {source_age.days} days"
                if source_age is not None
                else "for an unreadable length of time"
            )
            issues.append(
                {
                    "code": "source_version_untagged",
                    "detail": (
                        f"VERSION has been {source} on master {held}, but v{source} is not tagged; "
                        f"tag the merged release commit or revert VERSION (next: `{next_cmd}`)"
                    ),
                    "next_command": next_cmd,
                }
            )

    if published not in tagged:
        next_cmd = f'git tag -s v{published} <release-commit-sha> -m "v{published}" && git push origin v{published}'
        issues.append(
            {
                "code": "published_tag_missing",
                "detail": (
                    f"PUBLISHED_VERSION is {published}, but v{published} is absent "
                    f"(next: `{next_cmd}`)"
                ),
                "next_command": next_cmd,
            }
        )
    if published not in released:
        next_cmd = (
            f'unitares-github -- gh release create v{published} '
            f'--title "v{published}" --notes-file "$(git rev-parse --git-dir)/release-prep/release-notes-{published}.md"'
        )
        issues.append(
            {
                "code": "published_release_page_missing",
                "detail": (
                    f"PUBLISHED_VERSION is {published}, but v{published} has no published release page "
                    f"(next: `{next_cmd}`)"
                ),
                "next_command": next_cmd,
            }
        )
    published_digest = digests.get(f"v{published}")
    if published_digest is None:
        next_cmd = f"unitares-github -- gh workflow run publish-container.yml --ref v{published} -f ref=v{published}"
        issues.append(
            {
                "code": "published_image_missing",
                "detail": (
                    f"PUBLISHED_VERSION is {published}, but ghcr.io/{REPOSITORY}:v{published} is absent "
                    f"(next: `{next_cmd}`)"
                ),
                "next_command": next_cmd,
            }
        )

    if on_pypi is not None and _key(published) >= _key(FIRST_ON_PYPI) and published not in on_pypi:
        next_cmd = "unitares-github -- gh workflow run publish-server-pypi.yml --ref master"
        issues.append(
            {
                "code": "published_pypi_missing",
                "detail": (
                    f"PUBLISHED_VERSION is {published}, but PyPI has no unitares {published}, "
                    f"so `uvx unitares` serves an older one (next: `{next_cmd}`)"
                ),
                "next_command": next_cmd,
            }
        )

    latest_digest = digests.get("latest")
    if latest_digest is None:
        next_cmd = "see docs/operations/RELEASE_PROCESS.md#promoting-a-verified-container-manual-fallback"
        issues.append(
            {
                "code": "latest_image_missing",
                "detail": f"ghcr.io/{REPOSITORY}:latest is absent (next: `{next_cmd}`)",
                "next_command": next_cmd,
            }
        )
    elif published_digest is not None and latest_digest != published_digest:
        matches = sorted(
            (ref for ref, digest in digests.items() if ref != "latest" and digest == latest_digest),
            key=lambda ref: _key(ref[1:]),
        )
        serves = ", ".join(matches) if matches else "an image no checked tag names"
        if matches and _key(matches[-1][1:]) > _key(published):
            # Promotion already moved `latest` to the newer tag; the pin PR just needs to land.
            ahead_tag = matches[-1]
            next_cmd = f"unitares-github --read-only -- gh pr list --head publish/{ahead_tag} --state open"
        else:
            next_cmd = "see docs/operations/RELEASE_PROCESS.md#promoting-a-verified-container-manual-fallback"
        issues.append(
            {
                "code": "latest_not_published_version",
                "detail": (
                    f"latest serves {serves}, but PUBLISHED_VERSION is {published} "
                    f"(next: `{next_cmd}`)"
                ),
                "next_command": next_cmd,
            }
        )

    if newest is not None:
        if _key(newest) > _key(published):
            if newest not in released:
                next_cmd = (
                    f'unitares-github -- gh release create v{newest} '
                    f'--title "v{newest}" --notes-file "$(git rev-parse --git-dir)/release-prep/release-notes-{newest}.md"'
                )
            elif digests.get(f"v{newest}") is None:
                next_cmd = f"python3 scripts/ops/prepare_release.py --check-ghcr --version {newest}"
            else:
                next_cmd = f"unitares-github -- gh workflow run promote-release.yml -f tag=v{newest}"
            issues.append(
                {
                    "code": "release_awaiting_publication",
                    "detail": (
                        f"v{newest} is tagged, but PUBLISHED_VERSION is still {published}; "
                        f"verify and promote it, or record why it is skipped (next: `{next_cmd}`)"
                    ),
                    "next_command": next_cmd,
                }
            )
        if _key(source) < _key(newest):
            next_cmd = f"printf '%s\\n' '{newest}' > VERSION && python3 scripts/ops/version_manager.py --update"
            issues.append(
                {
                    "code": "source_version_behind_tag",
                    "detail": (
                        f"VERSION is {source}, older than the existing tag v{newest} "
                        f"(next: `{next_cmd}`)"
                    ),
                    "next_command": next_cmd,
                }
            )

    # The repository page's "Latest" badge. A newer release still awaiting
    # promotion may hold it; that lag is already reported above.
    if latest_release_read and published in released:
        expected = f"v{published}"
        pending = newest is not None and _key(newest) > _key(published) and latest_release == f"v{newest}"
        if latest_release != expected and not pending:
            next_cmd = f"unitares-github -- gh release edit {expected} --latest"
            issues.append(
                {
                    "code": "github_latest_not_published_version",
                    "detail": (
                        f"GitHub marks {latest_release or 'no release'} as Latest, but "
                        f"PUBLISHED_VERSION is {published} (next: `{next_cmd}`)"
                    ),
                    "next_command": next_cmd,
                }
            )

    # Every tag, not only the newest: a maintenance tag left unmerged must stay
    # visible after a newer mainline tag exists.
    for version in sorted(tagged - on_head, key=_key):
        next_cmd = (
            f"git checkout -b <author>/forward-merge-v{version}-<id> origin/master && "
            f"git merge --no-ff v{version} && unitares-github -- gh pr create --draft"
        )
        issues.append(
            {
                "code": "tag_not_on_master",
                "detail": (
                    f"v{version} is not an ancestor of master; forward-merge it "
                    f"(next: `{next_cmd}`)"
                ),
                "next_command": next_cmd,
            }
        )

    return {
        "status": "synced" if not issues else "drift",
        "synced": not issues,
        "source_version": source,
        "published_version": published,
        "newest_tag": f"v{newest}" if newest else None,
        "digests": digests,
        "issues": issues,
    }


def collect(root: Path = REPO_ROOT) -> dict[str, Any]:
    source = _read_version(root, "VERSION")
    published = _read_version(root, "PUBLISHED_VERSION")
    tagged = tagged_versions(root)
    on_head = {version for version in tagged if tag_on_head(root, version)}
    source_age, source_commit = source_untagged_for(root)
    newest = sorted(tagged, key=_key)[-5:]
    refs = ["latest", *{f"v{version}" for version in [*newest, published]}]
    try:
        released = released_versions({published, *newest})
        digests = image_digests(sorted(refs))
        latest_release = latest_release_tag()
        on_pypi = pypi_versions()
    except (OSError, KeyError, ValueError, json.JSONDecodeError) as exc:
        return {
            "status": "indeterminate",
            "synced": False,
            "source_version": source,
            "published_version": published,
            "newest_tag": f"v{newest[-1]}" if newest else None,
            "digests": {},
            "issues": [
                {
                    "code": "registry_unreadable",
                    "detail": f"release pages, GHCR or PyPI could not be read: {type(exc).__name__}: {exc}",
                }
            ],
        }
    return assess(
        source=source,
        published=published,
        tagged=tagged,
        on_head=on_head,
        released=released,
        digests=digests,
        source_age=source_age,
        source_age_read=True,
        source_commit=source_commit,
        latest_release=latest_release,
        latest_release_read=True,
        on_pypi=on_pypi,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", action="store_true", help="machine-readable output")
    args = parser.parse_args(argv)

    report = collect()
    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        print(
            "Server release sync: "
            f"source={report['source_version']} "
            f"published={report['published_version']} "
            f"newest_tag={report['newest_tag']} "
            f"status={report['status']}"
        )
        for issue in report["issues"]:
            print(f"- {issue['code']}: {issue['detail']}")

    # Drift is reported through the scheduled issue, not by reddening unrelated
    # work. An actual script crash still fails the workflow normally.
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
