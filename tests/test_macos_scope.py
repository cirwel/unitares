"""PR CI scope guards for macOS platform tests and isolated sidecar jobs."""

from __future__ import annotations

import ast
import os
import re
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = yaml.safe_load((ROOT / ".github/workflows/tests.yml").read_text())
JOBS = WORKFLOW["jobs"]


def _scope_script() -> str:
    return next(s["run"] for s in JOBS["macos-scope"]["steps"] if s.get("id") == "scope")


def _macos_test_entrypoints() -> tuple[str, ...]:
    """Parse pytest file targets directly from tests.yml so new macOS tests stay covered."""
    step = next(
        s["run"] for s in JOBS["macos-platform"]["steps"] if "pytest" in s.get("run", "")
    )
    found = [
        token.split("::", 1)[0]
        for token in re.findall(r"tests/[^\s\\]+?\.py(?:::\S+)?", step)
    ]
    assert found, "could not parse macos-platform pytest targets from tests.yml"
    # Pytest always loads repo-root conftest.py and tests/conftest.py.
    return tuple(dict.fromkeys([*found, "conftest.py", "tests/conftest.py"]))


def _run_outputs(
    tmp_path: Path,
    *,
    event: str = "pull_request",
    files: list[tuple[str, str]] | None = None,
    reported: int | None = None,
    gh_fails: bool = False,
) -> dict[str, str]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    listing = tmp_path / "listing.tsv"
    rows = files or []
    listing.write_text("".join(f"{name}\t{previous}\n" for name, previous in rows))
    (bin_dir / "gh").write_text(
        "#!/bin/bash\n"
        'if [ "$GH_FAILS" = true ]; then exit 1; fi\n'
        'cat "$LISTING"\n'
    )
    (bin_dir / "gh").chmod(0o755)
    out = tmp_path / "out"
    summary = tmp_path / "summary"
    out.unlink(missing_ok=True)
    summary.unlink(missing_ok=True)
    env = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "RUNNER_TEMP": str(tmp_path),
        "GITHUB_OUTPUT": str(out),
        "GITHUB_STEP_SUMMARY": str(summary),
        "GITHUB_REPOSITORY": "cirwel/unitares",
        "EVENT_NAME": event,
        "PR_NUMBER": "1",
        "REPORTED_FILES": str(len(rows) if reported is None else reported),
        "LISTING": str(listing),
        "GH_FAILS": "true" if gh_fails else "false",
    }
    result = subprocess.run(
        ["bash", "-e", "-o", "pipefail", "-c", _scope_script()],
        env=env,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    return dict(line.split("=", 1) for line in out.read_text().splitlines())


def _run(
    tmp_path: Path,
    *,
    event: str = "pull_request",
    files: list[tuple[str, str]] | None = None,
    reported: int | None = None,
    gh_fails: bool = False,
) -> str:
    return _run_outputs(
        tmp_path, event=event, files=files, reported=reported, gh_fails=gh_fails
    )["required"]


def _resolve_repo_modules(module: str) -> list[Path]:
    """Resolve a module and all enclosing package __init__.py files executed on import."""
    parts = [p for p in module.split(".") if p]
    if not parts:
        return []
    resolved: list[Path] = []
    for base in (ROOT, ROOT / "agents" / "sdk" / "src"):
        candidate_py = base.joinpath(*parts).with_suffix(".py")
        candidate_pkg = base.joinpath(*parts, "__init__.py")
        target = candidate_py if candidate_py.is_file() else (candidate_pkg if candidate_pkg.is_file() else None)
        if target is None:
            continue
        for i in range(1, len(parts)):
            parent_init = base.joinpath(*parts[:i], "__init__.py")
            if parent_init.is_file():
                resolved.append(parent_init)
        resolved.append(target)
        break
    return resolved


def _enclosing_package_parts(path: Path) -> list[str]:
    for base in (ROOT / "agents" / "sdk" / "src", ROOT):
        try:
            rel = path.relative_to(base)
            break
        except ValueError:
            continue
    else:
        return []
    parts = list(rel.with_suffix("").parts)
    if parts and parts[-1] == "__init__":
        return parts[:-1]
    return parts[:-1]


def _transitive_repo_imports(entrypoints: tuple[str, ...]) -> set[str]:
    visited: set[Path] = set()
    queue: list[Path] = [ROOT / ep for ep in entrypoints]
    while queue:
        path = queue.pop()
        if path in visited or not path.is_file():
            continue
        visited.add(path)
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        enclosing = _enclosing_package_parts(path)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    for target in _resolve_repo_modules(alias.name):
                        if target not in visited:
                            queue.append(target)
            elif isinstance(node, ast.ImportFrom):
                if node.level:
                    up = node.level - 1
                    parent = enclosing[: max(0, len(enclosing) - up)] if up else enclosing
                    mod = ".".join(parent + ([node.module] if node.module else []))
                else:
                    mod = node.module or ""
                if mod:
                    for target in _resolve_repo_modules(mod):
                        if target not in visited:
                            queue.append(target)
                for alias in node.names:
                    if alias.name == "*":
                        continue
                    sub = f"{mod}.{alias.name}" if mod else alias.name
                    for target in _resolve_repo_modules(sub):
                        if target not in visited:
                            queue.append(target)
    return {p.relative_to(ROOT).as_posix() for p in visited}


@pytest.mark.parametrize(
    ("files", "expected"),
    [
        # Pure docs / root markdown: skips macOS, Python sidecars, server-package, dashboard.
        (
            [("README.md", ""), ("docs/guides/CONSULT.md", "")],
            {"required": "false", "python_sidecars": "false", "server_package": "false", "dashboard_tests": "false"},
        ),
        (
            [("docs/public-site/page.template.html", "")],
            {"required": "false", "python_sidecars": "false", "server_package": "false", "dashboard_tests": "false"},
        ),
        # Skills: skips macOS, Python sidecars, dashboard; keeps server-package (setup.py packages skills/).
        (
            [("docs/changelog.d/documentation-x.md", ""), ("skills/governance-lifecycle/SKILL.md", "")],
            {"required": "false", "python_sidecars": "false", "server_package": "true", "dashboard_tests": "false"},
        ),
        # Dashboard: skips macOS and Python sidecars; keeps server-package and dashboard checks.
        (
            [("dashboard/redesign/sections/landing.js", "")],
            {"required": "false", "python_sidecars": "false", "server_package": "true", "dashboard_tests": "true"},
        ),
        # Isolated non-Python trees (formal, commands, non-lease_plane elixir apps).
        (
            [("formal/eisv.tla", ""), ("commands/closeout.md", ""), ("elixir/portal/lib/portal.ex", "")],
            {"required": "false", "python_sidecars": "false", "server_package": "false", "dashboard_tests": "false"},
        ),
        # Nested Markdown outside allowlisted directories (e.g. packaged db/postgres/README.md,
        # unitares/README.md, agents/sdk/README.md, src/NOTES.md) MUST fail closed.
        (
            [("unitares/README.md", "")],
            {"required": "true", "python_sidecars": "true", "server_package": "true", "dashboard_tests": "false"},
        ),
        (
            [("agents/sdk/README.md", "")],
            {"required": "true", "python_sidecars": "true", "server_package": "true", "dashboard_tests": "false"},
        ),
        (
            [("db/postgres/README.md", "")],
            {"required": "true", "python_sidecars": "true", "server_package": "true", "dashboard_tests": "false"},
        ),
        (
            [("src/NOTES.md", "")],
            {"required": "true", "python_sidecars": "true", "server_package": "true", "dashboard_tests": "false"},
        ),
        # elixir/lease_plane stays required (test_lease_plane_canonicalize reads canonicalize.ex).
        (
            [("elixir/lease_plane/lib/unitares_lease_plane/canonicalize.ex", "")],
            {"required": "true", "python_sidecars": "true", "server_package": "true", "dashboard_tests": "false"},
        ),
        # Python / script / dependency changes keep macOS, Python sidecars, and server-package required.
        (
            [("README.md", ""), ("src/substrate/peer_attestation.py", "")],
            {"required": "true", "python_sidecars": "true", "server_package": "true", "dashboard_tests": "false"},
        ),
        (
            [("tests/test_uds_listener.py", "")],
            {"required": "true", "python_sidecars": "true", "server_package": "true", "dashboard_tests": "false"},
        ),
        (
            [("scripts/unitares", "")],
            {"required": "true", "python_sidecars": "true", "server_package": "true", "dashboard_tests": "false"},
        ),
        (
            [("requirements/full.txt", "")],
            {"required": "true", "python_sidecars": "true", "server_package": "true", "dashboard_tests": "false"},
        ),
        # Workflow edits force every lane, including dashboard.
        (
            [(".github/workflows/tests.yml", "")],
            {"required": "true", "python_sidecars": "true", "server_package": "true", "dashboard_tests": "true"},
        ),
        # Dependency regression script edits force dashboard checks too.
        (
            [("scripts/dev/check_dependency_regression.py", "")],
            {"required": "true", "python_sidecars": "true", "server_package": "true", "dashboard_tests": "true"},
        ),
        # Renames count under both names: moving code or dashboard files into docs/ still counts.
        (
            [("docs/notes.md", "src/lease_plane/canonicalize.py")],
            {"required": "true", "python_sidecars": "true", "server_package": "true", "dashboard_tests": "false"},
        ),
        (
            [("docs/notes.md", "dashboard/package.json")],
            {"required": "false", "python_sidecars": "false", "server_package": "true", "dashboard_tests": "true"},
        ),
    ],
)
def test_scope_outputs_match_file_isolation_contract(tmp_path, files, expected):
    assert _run_outputs(tmp_path, files=files) == expected


def test_pushes_and_merge_groups_always_run_every_lane(tmp_path):
    all_true = {
        "required": "true",
        "python_sidecars": "true",
        "server_package": "true",
        "dashboard_tests": "true",
    }
    for event in ("push", "merge_group"):
        case = tmp_path / event
        case.mkdir()
        assert _run_outputs(case, event=event, files=[("README.md", "")]) == all_true


def test_an_incomplete_or_unreadable_file_list_fails_closed_for_every_lane(tmp_path):
    all_true = {
        "required": "true",
        "python_sidecars": "true",
        "server_package": "true",
        "dashboard_tests": "true",
    }
    (tmp_path / "short").mkdir()
    (tmp_path / "failed").mkdir()
    (tmp_path / "empty").mkdir()
    # GitHub lists at most 3,000 files; fewer rows than the reported count fails closed.
    assert _run_outputs(tmp_path / "short", files=[("README.md", "")], reported=3500) == all_true
    assert _run_outputs(tmp_path / "failed", files=[("README.md", "")], gh_fails=True) == all_true
    assert _run_outputs(tmp_path / "empty", files=[], reported=0) == all_true


def test_macos_skip_patterns_do_not_overlap_macos_test_import_closure(tmp_path):
    """Any file transitively imported by macos-platform tests or conftest.py must keep required=true."""
    entrypoints = _macos_test_entrypoints()
    imported = sorted(_transitive_repo_imports(entrypoints))
    assert "conftest.py" in imported and "tests/conftest.py" in imported
    assert "agents/sdk/src/unitares_sdk/__init__.py" in imported
    assert len(imported) >= 400, f"unexpectedly small import closure: {len(imported)}"
    case_dir = tmp_path / "case"
    case_dir.mkdir()
    for rel in imported:
        assert _run(case_dir, files=[(rel, "")]) == "true", (
            f"macos-scope erroneously skipped {rel}, which is in the macOS test import closure"
        )


def test_the_gate_accepts_skips_only_on_the_scope_decision():
    gate = JOBS["test"]
    assert "macos-scope" in gate["needs"] and "macos-platform" in gate["needs"]
    assert "native-bootstrap" in gate["needs"]
    steps = {s["name"]: s for s in gate["steps"]}
    assert steps["Require the macOS scope decision"]["if"] == "${{ needs.macos-scope.result != 'success' }}"

    macos_cond = steps["Require the macOS platform tests to pass"]["if"]
    assert "needs.macos-scope.outputs.required == 'false'" in macos_cond
    assert "needs.macos-platform.result == 'skipped'" in macos_cond

    bootstrap_cond = steps["Require native bootstrap and recovery acceptance to pass"]["if"]
    assert "needs.macos-scope.outputs.python_sidecars == 'false'" in bootstrap_cond
    assert "needs.native-bootstrap.result == 'skipped'" in bootstrap_cond

    platform = JOBS["macos-platform"]
    assert platform["needs"] == "macos-scope"
    assert platform["if"] == "${{ needs.macos-scope.outputs.required == 'true' }}"
    assert platform["runs-on"] == "macos-latest"

    assert JOBS["resolve-native-bootstrap-image"]["needs"] == "macos-scope"
    assert JOBS["resolve-native-bootstrap-image"]["if"] == "${{ needs.macos-scope.outputs.python_sidecars == 'true' }}"
    for job_id, out_key in (
        ("sdk-package", "python_sidecars"),
        ("mcp-newest", "python_sidecars"),
        ("server-package", "server_package"),
    ):
        assert JOBS[job_id]["needs"] == "macos-scope"
        assert JOBS[job_id]["if"] == (
            f"${{{{ !cancelled() && (needs.macos-scope.result != 'success' "
            f"|| needs.macos-scope.outputs.{out_key} != 'false') }}}}"
        )

    # dashboard is a required status check: always runs, fails closed if scope
    # failed/omitted dashboard_tests, and skips npm steps only on explicit false.
    dashboard = JOBS["dashboard"]
    assert dashboard["needs"] == "macos-scope"
    assert dashboard["if"] == "${{ always() }}"
    dsteps = {s["name"]: s for s in dashboard["steps"]}
    assert (
        dsteps["Require scope decision for dashboard checks"]["if"]
        == "${{ needs.macos-scope.result != 'success' || (needs.macos-scope.outputs.dashboard_tests != 'true' && needs.macos-scope.outputs.dashboard_tests != 'false') }}"
    )
    assert (
        dsteps["Report skipped dashboard checks on non-dashboard PR"]["if"]
        == "${{ needs.macos-scope.outputs.dashboard_tests == 'false' }}"
    )

    scope = JOBS["macos-scope"]
    assert scope["permissions"] == {"contents": "read", "pull-requests": "read"}
    # Event fields reach the shell only through env.
    assert "github.event" not in _scope_script()
