#!/usr/bin/env python3
"""Report artifacts whose own version series has drifted from the repository.

This repository carries several release series that do not move with `VERSION`:
the Python SDK under `agents/sdk/` has its own `sdk-v*` tags and its own PyPI
version, and `skills/` is mirrored byte-for-byte into the separately tagged
`unitares-governance-plugin`.

`version_manager.py` guards the server version thoroughly, checking
source-version references against `VERSION` and published-release pins
against `PUBLISHED_VERSION`.
Nothing watched the other series. So `agents/sdk/` accumulated four commits and
a new public method across two server releases while PyPI still served 0.1.0,
and the skills bundle shipped guidance the server had already changed. Neither
was reported, because no check was looking at the seam between a directory and
a tag that lives outside `VERSION`'s reach.

Blocking on a release tree (VERSION not yet tagged), advisory everywhere else:
a drifted series is a decision the release owner should make on purpose, and a
warning nobody is required to read is the failure mode this exists to fix.

Usage:
    python scripts/ci/release_series_drift.py           # gate on a release tree
    python scripts/ci/release_series_drift.py --list    # report, always exit 0
"""

from __future__ import annotations

import importlib.util
import os
import re
import subprocess
import sys
import tarfile
import tempfile
import tomllib
from pathlib import Path

SEMVER = re.compile(r"^(\d+)\.(\d+)\.(\d+)$")
# Declared by the release entry once the plugin carrying this bundle is cut.
RECUT = re.compile(r"<!--\s*plugin-bundle-recut:\s*(v[\d.]+)\s*-->")

REPO_ROOT = Path(__file__).resolve().parents[2]
VERSION_FILE = REPO_ROOT / "VERSION"

# Where a plugin release's skills fingerprint is read. `{tag}` is the declared
# plugin tag. The environment variable exists for tests (a file:// template).
PLUGIN_MANIFEST_URL = os.environ.get(
    "UNITARES_PLUGIN_MANIFEST_URL",
    "https://raw.githubusercontent.com/cirwel/unitares-governance-plugin/{tag}/skills/SKILLS_MANIFEST.sha256",
)

SERIES = [
    {
        "name": "unitares-sdk",
        # agents/sdk/README.md is excluded on purpose, not because it is
        # harmless to PyPI — it IS the package's rendered project page
        # (pyproject.toml `readme = "README.md"`) — but because one of its
        # lines is a cross-reference to the SERVER's own release tag ("install
        # the SDK as it shipped with server release vX.Y.Z"), which every
        # server release updates regardless of whether SDK code moved. Without
        # this exclusion that update alone reads as an unbumped SDK change on
        # every single server release, forever. A genuine SDK-facing README
        # edit (API docs, usage examples) still needs a human to notice and
        # bump the version — this narrows what CI enforces automatically, it
        # does not change what a careful author owes the PyPI page.
        "paths": ["agents/sdk", ":(exclude)agents/sdk/README.md"],
        "tag_pattern": r"sdk-v\d+\.\d+\.\d+",
        "tag_glob": "refs/tags/sdk-v*",
        "tag_prefix": "sdk-v",
        "version_file": "agents/sdk/pyproject.toml",
        "consumer": "PyPI",
        "resolution": (
            "bump `version` in agents/sdk/pyproject.toml, then tag `sdk-v<new>` "
            "at the merged commit (publish-sdk.yml refuses a mismatched tag)"
        ),
    },
    {
        # The plugin's tags live in another repository. What this check can say
        # locally is exact: the bundle this tree ships is not the bundle the
        # last server release shipped. The release entry then names the plugin
        # release that carries it, and main() compares that tag's published
        # fingerprint (recut_carries_bundle).
        # skills/.attestations/ is excluded here to match the bundle fingerprint
        # in scripts/dev/skills_manifest.py (and the plugin parity check), which
        # deliberately omits .attestations/ so re-stamping an attestation after
        # a cited server file moves does not force a plugin release recut when no
        # SKILL.md content changed (plugin consumers keep the prior attestation
        # files until the next plugin release).
        "name": "plugin skills bundle",
        "paths": ["skills", ":(exclude)skills/.attestations"],
        "tag_pattern": r"v\d+\.\d+\.\d+",
        "tag_glob": "refs/tags/v*",
        "tag_prefix": "v",
        "version_file": None,
        "consumer": "unitares-governance-plugin",
        "resolution": (
            "run scripts/dev/sync-plugin-skills.sh (mirrors skills/ and writes "
            "the fingerprint manifest into the plugin), and cut a plugin release "
            "carrying it"
        ),
    },
]


def _git(*args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(REPO_ROOT), *args],
        capture_output=True, text=True, check=True,
    ).stdout.strip()


def latest_tag(glob: str, pattern: str, anchor: str = "HEAD") -> str | None:
    describe_glob = glob.removeprefix("refs/tags/")
    if describe_glob == "v*":
        describe_glob = "v[0-9]*.[0-9]*.[0-9]*"
    proc = subprocess.run(
        ["git", "-C", str(REPO_ROOT), "describe", "--tags", "--abbrev=0", "--match", describe_glob, anchor],
        capture_output=True,
        text=True,
    )
    if proc.returncode == 0:
        candidate = proc.stdout.strip()
        if re.fullmatch(pattern, candidate):
            return candidate

    out = _git("for-each-ref", "--sort=-creatordate",
               "--format=%(refname:short)", glob)
    for tag in out.splitlines():
        if re.fullmatch(pattern, tag):
            return tag
    return None


RELEASE_CHORE = re.compile(r"^chore\(release\):", re.IGNORECASE)


def _version_at(ref: str) -> str | None:
    proc = subprocess.run(
        ["git", "-C", str(REPO_ROOT), "show", f"{ref}:VERSION"],
        capture_output=True,
        text=True,
    )
    return proc.stdout.strip() if proc.returncode == 0 else None


def _is_ancestor(commit: str, of: str) -> bool:
    return subprocess.run(
        ["git", "-C", str(REPO_ROOT), "merge-base", "--is-ancestor", commit, of],
        capture_output=True,
    ).returncode == 0


def _merge_base(a: str, b: str) -> str | None:
    proc = subprocess.run(
        ["git", "-C", str(REPO_ROOT), "merge-base", a, b],
        capture_output=True,
        text=True,
    )
    return proc.stdout.strip() if proc.returncode == 0 and proc.stdout.strip() else None


def _base_branch(version: str | None = None) -> str | None:
    """The upstream target branch (`origin/release/X.Y` or `origin/master`), if visible."""
    branch_proc = subprocess.run(
        ["git", "-C", str(REPO_ROOT), "symbolic-ref", "-q", "--short", "HEAD"],
        capture_output=True,
        text=True,
    )
    branch = branch_proc.stdout.strip() if branch_proc.returncode == 0 else ""
    if branch.startswith("release/"):
        ref = f"origin/{branch}"
        if subprocess.run(
            ["git", "-C", str(REPO_ROOT), "rev-parse", "--verify", "-q", ref],
            capture_output=True,
        ).returncode == 0:
            return ref

    for ref in ("origin/master", "origin/main"):
        if subprocess.run(
            ["git", "-C", str(REPO_ROOT), "rev-parse", "--verify", "-q", ref],
            capture_output=True,
        ).returncode == 0:
            if version and "." in version:
                series_ref = f"origin/release/{version.rsplit('.', 1)[0]}"
                if subprocess.run(
                    ["git", "-C", str(REPO_ROOT), "rev-parse", "--verify", "-q", series_ref],
                    capture_output=True,
                ).returncode == 0:
                    mb_series = _merge_base(series_ref, "HEAD")
                    if mb_series and not _is_ancestor(mb_series, ref):
                        return series_ref
            return ref

    if version and "." in version:
        series_ref = f"origin/release/{version.rsplit('.', 1)[0]}"
        if subprocess.run(
            ["git", "-C", str(REPO_ROOT), "rev-parse", "--verify", "-q", series_ref],
            capture_output=True,
        ).returncode == 0:
            return series_ref
    return None


def release_anchor(version: str) -> str:
    """Commit on the first-parent chain that cut `version`."""
    dirty = subprocess.run(
        ["git", "-C", str(REPO_ROOT), "diff", "--quiet", "HEAD", "--", "VERSION", "docs/CHANGELOG.md"],
        capture_output=True,
    )
    if dirty.returncode != 0:
        return "HEAD"

    base = _base_branch(version)
    if base and _version_at(base) != version:
        return "HEAD"

    proc = subprocess.run(
        ["git", "-C", str(REPO_ROOT), "log", "--first-parent", "--format=%H\t%s", "HEAD"],
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        return "HEAD"

    for line in proc.stdout.splitlines():
        sha, _, subject = line.partition("\t")
        if _version_at(sha) != version:
            break
        if RELEASE_CHORE.match(subject) or _version_at(f"{sha}^1") != version:
            return sha
    return "HEAD"


def declared_version(relative: str | None, anchor: str = "HEAD") -> str | None:
    """The version the series declares, or None when it cannot be read.

    None is an indeterminate result, not a benign one. A missing or malformed
    version file used to fall through to "not blocking", so deleting the file
    cleared the gate.
    """
    if relative is None:
        return None
    head_sha = _git("rev-parse", "HEAD")
    if anchor not in ("HEAD", head_sha):
        proc = subprocess.run(
            ["git", "-C", str(REPO_ROOT), "show", f"{anchor}:{relative}"],
            capture_output=True,
            text=True,
        )
        if proc.returncode != 0:
            return None
        try:
            return tomllib.loads(proc.stdout)["project"]["version"]
        except (tomllib.TOMLDecodeError, KeyError):
            return None
    path = REPO_ROOT / relative
    if not path.exists():
        return None
    try:
        with path.open("rb") as handle:
            return tomllib.load(handle)["project"]["version"]
    except (tomllib.TOMLDecodeError, KeyError):
        return None


def _parts(version: str | None) -> tuple[int, int, int] | None:
    if version is None:
        return None
    match = SEMVER.match(version.strip())
    return tuple(int(g) for g in match.groups()) if match else None


def is_forward_bump(declared: str | None, tagged: str | None) -> bool | None:
    """True when declared is strictly newer than tagged; None when unknowable.

    This was raw string inequality, so `0.1` and `0.1.0.0` (equal to `0.1.0`),
    the downgrade `0.0.9`, and the literal `banana` all read as "already
    bumped". A version that is merely DIFFERENT does not mean a consumer can
    reach the change.
    """
    left, right = _parts(declared), _parts(tagged)
    if left is None or right is None:
        return None
    return left > right


def recut_declared() -> str | None:
    """The plugin release the changelog entry says carries this bundle."""
    changelog = REPO_ROOT / "docs" / "CHANGELOG.md"
    version = VERSION_FILE.read_text(encoding="utf-8").strip()
    if not changelog.exists():
        return None
    text = changelog.read_text(encoding="utf-8")
    start = text.find(f"## [{version}]")
    if start == -1:
        return None
    nxt = text.find("\n## [", start + 1)
    section = text[start:] if nxt == -1 else text[start:nxt]
    match = RECUT.search(section)
    return match.group(1) if match else None


def _skills_manifest_module():
    """scripts/dev/skills_manifest.py, the one definition of the bundle fingerprint."""
    path = REPO_ROOT / "scripts" / "dev" / "skills_manifest.py"
    if not path.is_file():
        return None
    spec = importlib.util.spec_from_file_location("skills_manifest", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _skills_at(anchor: str, into: Path) -> Path:
    """The skills/ tree as it stands at `anchor`, extracted under `into`."""
    archive = subprocess.run(["git", "-C", str(REPO_ROOT), "archive", "--format=tar", anchor, "skills"],
                             capture_output=True, check=True).stdout
    archive_path = into / "skills.tar"
    archive_path.write_bytes(archive)
    with tarfile.open(archive_path) as tar:
        tar.extractall(into, filter="data")
    return into / "skills"


def recut_carries_bundle(tag: str, anchor: str = "HEAD") -> tuple[bool, str]:
    """Whether the declared plugin release ships the bundle the release at `anchor` ships.

    The declaration alone cleared the gate until 2026-12-22. v5.1.1 was first
    declared as carried by plugin v0.4.75 and the gate passed, though a skills
    change merged afterwards (#3596) was not in v0.4.75. Only a hand comparison
    caught it. So the declared tag's own fingerprint is now read and compared
    with this tree's. A tag that does not exist yet, or cannot be read, does
    not clear the gate: the plugin must be tagged before a release names it.
    The bundle compared is the one at the release anchor that main() inspects,
    not the working tree: a skills change that merges after the release commit
    belongs to the next release.
    """
    module = _skills_manifest_module()
    if module is None:
        return False, "scripts/dev/skills_manifest.py is missing, so the bundle cannot be compared"
    url = PLUGIN_MANIFEST_URL.format(tag=tag)
    try:
        fetched = subprocess.run(["curl", "-fsSL", "--max-time", "20", url],
                                 capture_output=True, text=True, timeout=40)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, f"could not read plugin {tag}'s skills fingerprint ({type(exc).__name__})"
    if fetched.returncode != 0:
        return False, (f"could not read plugin {tag}'s skills fingerprint "
                       f"(curl exit {fetched.returncode}); tag the plugin release before naming it")
    with tempfile.TemporaryDirectory() as scratch:
        try:
            skills = _skills_at(anchor, Path(scratch))
        except (subprocess.CalledProcessError, tarfile.TarError, OSError) as exc:
            return False, f"could not read skills/ at {anchor} ({type(exc).__name__})"
        expected = module.build_manifest(skills)
        files = len(module._iter_skill_files(skills))
    if fetched.stdout == expected:
        return True, f"plugin {tag} ships this bundle ({files} files, fingerprint verified)"
    return False, f"plugin {tag} ships a different skills bundle than this tree"


def is_release_tree() -> bool:
    """True when VERSION names a release this tree has not actually shipped.

    Membership by NAME is not enough: a tag with the right name on a commit this
    tree never saw is an abandoned tagging attempt, and standing the gate down on
    it would let an operator mistake switch the check off.
    """
    version = VERSION_FILE.read_text(encoding="utf-8").strip()
    tags = _git("for-each-ref", "--format=%(refname:short)", "refs/tags/v*").splitlines()
    if f"v{version}" not in tags:
        return True
    commit = _git("rev-list", "-n", "1", f"v{version}")
    return subprocess.run(
        ["git", "-C", str(REPO_ROOT), "merge-base", "--is-ancestor", commit, "HEAD"],
        capture_output=True,
    ).returncode != 0


def inspect(series: dict, anchor: str = "HEAD") -> dict | None:
    tag = latest_tag(series["tag_glob"], series["tag_pattern"], anchor=anchor)
    if tag is None:
        return None

    commits = _git("log", "--no-merges", "--format=%h %s",
                   f"{tag}..{anchor}", "--", *series["paths"]).splitlines()
    if not commits:
        return None

    declared = declared_version(series["version_file"], anchor=anchor)
    tagged = tag[len(series["tag_prefix"]):] if series["version_file"] else None
    forward = is_forward_bump(declared, tagged) if series["version_file"] else None

    return {
        "series": series,
        "tag": tag,
        "commits": commits,
        "declared": declared,
        "tagged": tagged,
        # Blocking unless the declared version is demonstrably NEWER than the
        # published one. "Not provably forward" covers equal, older, malformed,
        # and unreadable — every one of which leaves a consumer unable to reach
        # the change, and every one of which used to pass.
        "unreachable": series["version_file"] is not None and forward is not True,
        "indeterminate": series["version_file"] is not None and forward is None,
    }


def main() -> int:
    list_only = "--list" in sys.argv
    release = is_release_tree()
    version = VERSION_FILE.read_text(encoding="utf-8").strip()
    anchor = release_anchor(version) if release else "HEAD"

    # No tags for a series is "cannot measure", not "nothing to report". The
    # previous version returned the same clean exit for a repository with tags
    # fetched and one without.
    # A series whose paths do not exist here is not applicable; a series whose
    # paths DO exist but has no visible tag is unmeasurable, which is different
    # from clean.
    present = [s for s in SERIES
               if any((REPO_ROOT / path).exists() for path in s["paths"])]
    missing = [s["name"] for s in present
               if latest_tag(s["tag_glob"], s["tag_pattern"], anchor=anchor) is None]
    if missing:
        print(f"[series-drift] no tags visible for: {', '.join(missing)} — the "
              "baseline cannot be established. Check out with fetch-depth: 0.",
              file=sys.stderr)
        return 0 if list_only else 1

    findings = [f for f in (inspect(s, anchor=anchor) for s in present) if f]
    if not findings:
        print("[series-drift] every tracked series is level with its tag")
        return 0

    blocking = 0
    for finding in findings:
        series = finding["series"]
        print()
        print(f"[series-drift] {series['name']}: {len(finding['commits'])} "
              f"commit(s) since {finding['tag']}")
        for line in finding["commits"]:
            print(f"    {line}")
        if series["version_file"] is not None:
            if finding["indeterminate"]:
                state = "unreadable or not a semantic version"
            elif finding["unreachable"]:
                state = f"not newer than the published {finding['tagged']}"
            else:
                state = f"newer than the published {finding['tagged']}"
            print(f"    declared version: {finding['declared']} ({state})")

        if finding["unreachable"]:
            print(f"    {series['consumer']} cannot reach these changes")
            print(f"    resolution: {series['resolution']}")
            blocking += 1
        elif series["version_file"] is None:
            # The plugin's tags live in another repository. The release entry
            # names the plugin release that carries this bundle, and that tag's
            # published fingerprint is compared with this tree's. Without a
            # declaration the gate was unsatisfiable; with an unchecked one it
            # passed a plugin release that lacked a later skills change.
            recut = recut_declared()
            if recut:
                carried, why = recut_carries_bundle(recut, anchor=anchor)
                print(f"    declared as carried by plugin {recut}: {why}")
                if not carried:
                    print(f"    resolution: {series['resolution']}, tag it, then name "
                          f"that tag in the release entry")
                    blocking += 1
            else:
                print(f"    this tree ships a different bundle than {finding['tag']} did")
                print(f"    resolution: {series['resolution']}, then declare it "
                      f"in the release entry:")
                print(f"        <!-- plugin-bundle-recut: vX.Y.Z -->")
                blocking += 1

    print()
    if not blocking:
        print("[series-drift] advisory only — every drifted series has already "
              "moved its version")
        return 0

    if not release:
        print(f"[series-drift] advisory: {blocking} series needs attention. "
              "This becomes blocking on a release tree.")
        return 0

    print(f"[series-drift] {blocking} series needs a decision before this "
          "release is tagged.")
    print("Resolve it, or declare the resolution where the script can read it.")
    return 0 if list_only else 1


if __name__ == "__main__":
    sys.exit(main())
