"""CI scope guards for macOS platform tests and isolated sidecar jobs."""

from __future__ import annotations

import ast
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = yaml.safe_load((ROOT / ".github/workflows/tests.yml").read_text())
NIGHTLY = yaml.safe_load((ROOT / ".github/workflows/macos-nightly.yml").read_text())
JOBS = WORKFLOW["jobs"]

SHA_A = "a" * 40
SHA_B = "b" * 40
ZERO_SHA = "0" * 40

# Full-stack macOS-guarded integration tests outside the lightweight PR
# macos-platform slice because they import dashboard_auth/server routes.
# They MUST still be covered by macos-nightly.yml; adding any new darwin/APFS
# skip anywhere under tests/ fails until it is selected in tests.yml (or added
# here AND to macos-nightly.yml).
KNOWN_UNCOVERED_MACOS_TESTS = {
    "tests/test_hub_handoff.py::test_the_real_socket_listener_stamps_what_the_gate_reads",
    "tests/test_hub_handoff.py::test_a_case_alias_of_the_approval_page_is_refused_where_it_resolves",
    "tests/test_dashboard_token_injection.py::test_snapshot_gate_holds_for_every_name_of_the_file",
}


def _scope_script() -> str:
    return next(s["run"] for s in JOBS["macos-scope"]["steps"] if s.get("id") == "scope")


def _pytest_step(workflow_jobs: dict, job_id: str) -> dict:
    return next(s for s in workflow_jobs[job_id]["steps"] if "pytest" in s.get("run", ""))


def _pytest_steps(workflow_jobs: dict, job_id: str) -> list[dict]:
    return [s for s in workflow_jobs[job_id]["steps"] if "pytest" in s.get("run", "")]


def _pytest_targets(step: dict) -> tuple[str, ...]:
    found = re.findall(r"tests/[^\s\\]+?\.py(?:::\S+)?", step["run"])
    assert found, "could not parse macos-platform pytest targets"
    return tuple(dict.fromkeys(found))


def _macos_test_targets() -> tuple[str, ...]:
    """Parse exact pytest file[::func] targets directly from tests.yml."""
    return _pytest_targets(_pytest_step(JOBS, "macos-platform"))


def _run_outputs(
    tmp_path: Path,
    *,
    event: str = "pull_request",
    files: list[tuple[str, str]] | None = None,
    reported: int | None = None,
    compare_status: str = "ahead",
    push_before: str = SHA_A,
    push_sha: str = SHA_B,
    pr_head_sha: str = SHA_B,
    pr_live_shas: list[str] | None = None,
    prev_push_runs: list[dict[str, str]] | None = None,
    gh_fails: bool = False,
    gh_fail_on: str = "",
) -> dict[str, str]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    rows = files or []
    listing = tmp_path / "listing.tsv"
    listing.write_text("".join(f"{name}\t{previous}\n" for name, previous in rows))
    compare_fixture = tmp_path / "compare_fixture.json"
    compare_fixture.write_text(
        json.dumps(
            {
                "status": compare_status,
                "files": [
                    {"filename": name, **({"previous_filename": previous} if previous else {})}
                    for name, previous in rows
                ],
            }
        )
    )
    runs_fixture = tmp_path / "runs_fixture.json"
    runs_fixture.write_text(
        json.dumps(
            {
                "workflow_runs": (
                    [{"status": "completed", "conclusion": "success"}]
                    if prev_push_runs is None
                    else prev_push_runs
                )
            }
        )
    )
    shas_fixture = tmp_path / "pr_shas.txt"
    shas_fixture.write_text("\n".join(pr_live_shas or [pr_head_sha, pr_head_sha]) + "\n")
    sha_idx = tmp_path / "pr_sha_idx"
    sha_idx.write_text("0")

    (bin_dir / "gh").write_text(
        "#!/bin/bash\n"
        'if [ "$GH_FAILS" = true ]; then exit 1; fi\n'
        'if [ -n "$GH_FAIL_ON" ] && [[ "$*" == *"$GH_FAIL_ON"* ]]; then exit 1; fi\n'
        'case "$*" in\n'
        '  *"/compare/"*) cat "$COMPARE_FIXTURE" ;;\n'
        '  *"/workflows/tests.yml/runs"*) cat "$RUNS_FIXTURE" ;;\n'
        '  *"/pulls/"*"/files"*) cat "$LISTING" ;;\n'
        '  *"/pulls/"*) idx=$(cat "$SHA_IDX"); echo $((idx + 1)) > "$SHA_IDX"; '
        'sed -n "$((idx + 1))p" "$SHAS_FIXTURE" ;;\n'
        "  *) exit 1 ;;\n"
        "esac\n"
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
        "PR_HEAD_SHA": pr_head_sha,
        "REPORTED_FILES": str(len(rows) if reported is None else reported),
        "PUSH_BEFORE": push_before,
        "PUSH_SHA": push_sha,
        "LISTING": str(listing),
        "COMPARE_FIXTURE": str(compare_fixture),
        "RUNS_FIXTURE": str(runs_fixture),
        "SHAS_FIXTURE": str(shas_fixture),
        "SHA_IDX": str(sha_idx),
        "GH_FAILS": "true" if gh_fails else "false",
        "GH_FAIL_ON": gh_fail_on,
    }
    result = subprocess.run(
        ["bash", "-e", "-o", "pipefail", "-c", _scope_script()],
        env=env,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    return dict(line.split("=", 1) for line in out.read_text().splitlines())


def _run(tmp_path: Path, **kwargs) -> str:
    return _run_outputs(tmp_path, **kwargs)["required"]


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
    if parts:
        return parts[:-1]
    return []


def _import_targets_in_nodes(nodes: list[ast.AST], enclosing: list[str]) -> list[Path]:
    targets: list[Path] = []
    for root_node in nodes:
        for node in ast.walk(root_node):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    targets.extend(_resolve_repo_modules(alias.name))
            elif isinstance(node, ast.ImportFrom):
                if node.level:
                    up = node.level - 1
                    parent = enclosing[: max(0, len(enclosing) - up)] if up else enclosing
                    mod = ".".join(parent + ([node.module] if node.module else []))
                else:
                    mod = node.module or ""
                if mod:
                    targets.extend(_resolve_repo_modules(mod))
                for alias in node.names:
                    if alias.name == "*":
                        continue
                    sub = f"{mod}.{alias.name}" if mod else alias.name
                    targets.extend(_resolve_repo_modules(sub))
    return targets


def _module_level_non_def_nodes(tree: ast.Module) -> list[ast.AST]:
    """Top-level statements except function/class definitions (keeps conditional imports)."""
    return [
        node
        for node in tree.body
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
    ]


def _reachable_module_nodes(tree: ast.Module, target_name: str) -> list[ast.AST]:
    """Module-level imports/statements plus the selected function/class and same-file helpers."""
    defs: dict[str, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef] = {
        node.name: node
        for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
    }
    assert target_name in defs, f"selected pytest target {target_name!r} not found"
    selected: list[ast.AST] = _module_level_non_def_nodes(tree)
    seen: set[str] = set()
    stack = [target_name]
    while stack:
        current = stack.pop()
        if current in seen or current not in defs:
            continue
        seen.add(current)
        node = defs[current]
        selected.append(node)
        for sub in ast.walk(node):
            if isinstance(sub, ast.Name) and sub.id in defs and sub.id not in seen:
                stack.append(sub.id)
    return selected


def _transitive_repo_imports_for_targets(targets: tuple[str, ...]) -> set[str]:
    visited_files: set[Path] = set()
    queue: list[Path] = []
    selected_files: set[Path] = set()

    for target in targets:
        rel_file, sep, func_name = target.partition("::")
        path = ROOT / rel_file
        assert path.is_file(), f"missing target file: {rel_file}"
        selected_files.add(path)
        if not sep:
            queue.append(path)
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        enclosing = _enclosing_package_parts(path)
        nodes = _reachable_module_nodes(tree, func_name)
        for mod_path in _import_targets_in_nodes(nodes, enclosing):
            if mod_path not in visited_files:
                queue.append(mod_path)

    while queue:
        path = queue.pop()
        if path in visited_files or not path.is_file():
            continue
        visited_files.add(path)
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        enclosing = _enclosing_package_parts(path)
        for mod_path in _import_targets_in_nodes([tree], enclosing):
            if mod_path not in visited_files:
                queue.append(mod_path)

    return {p.relative_to(ROOT).as_posix() for p in visited_files | selected_files}


def _has_macos_skip_call_or_decorator(node: ast.AST, markers: tuple[str, ...]) -> bool:
    """Inspect only skip calls, their guarding `if` condition, and `skipif` decorators."""
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        for dec in node.decorator_list:
            text = ast.unparse(dec).lower()
            if "mark.skipif" in text and any(m in text for m in markers):
                return True
    for sub in ast.walk(node):
        if isinstance(sub, ast.If):
            test_text = ast.unparse(sub.test).lower()
            body_text = " ".join(ast.unparse(s).lower() for s in sub.body)
            if "pytest.skip" in body_text and any(m in test_text or m in body_text for m in markers):
                return True
        elif isinstance(sub, ast.Call) and "pytest.skip" in ast.unparse(sub.func).lower():
            args_text = " ".join(ast.unparse(a).lower() for a in (*sub.args, *sub.keywords))
            if any(m in args_text for m in markers):
                return True
    return False


def _darwin_skip_nodeids() -> set[str]:
    """Find macOS/APFS-guarded tests across tests/, including methods, skipif, and helpers."""
    markers = ("macos", "darwin", "/private/var", "case-sensitive", "launchd", "local_peerpid", "_is_case_insensitive")
    found: set[str] = set()
    for path in sorted((ROOT / "tests").rglob("*.py")):
        if path.name == "test_macos_scope.py":
            continue
        if not (path.name.startswith("test_") or path.name.endswith("_test.py")):
            continue
        rel = path.relative_to(ROOT).as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=rel)
        module_pytestmark = any(
            isinstance(stmt, ast.Assign)
            and any(isinstance(t, ast.Name) and t.id == "pytestmark" for t in stmt.targets)
            and "skip" in ast.unparse(stmt).lower()
            and any(m in ast.unparse(stmt).lower() for m in markers)
            for stmt in tree.body
        )
        helpers = {
            node.name: node
            for node in tree.body
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and not node.name.startswith("test_")
            and _has_macos_skip_call_or_decorator(node, markers)
        }

        def _is_macos_skip(node: ast.AST) -> bool:
            if module_pytestmark or _has_macos_skip_call_or_decorator(node, markers):
                return True
            return any(
                isinstance(sub, ast.Name) and sub.id in helpers
                for sub in ast.walk(node)
            )

        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test_"):
                if _is_macos_skip(node):
                    found.add(f"{rel}::{node.name}")
            elif isinstance(node, ast.ClassDef):
                class_skip = _has_macos_skip_call_or_decorator(node, markers)
                for item in node.body:
                    if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and item.name.startswith("test_"):
                        if class_skip or _is_macos_skip(item):
                            found.add(f"{rel}::{node.name}::{item.name}")
    return found


@pytest.mark.parametrize(
    ("files", "expected"),
    [
        # Pure docs / root markdown: skips every optional lane.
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
        # Unrelated Python / packaged Markdown / Elixir files skip macOS (positive allowlist)
        # while keeping Python sidecars and server-package fail-closed.
        (
            [("unitares/README.md", "")],
            {"required": "false", "python_sidecars": "true", "server_package": "true", "dashboard_tests": "false"},
        ),
        (
            [("agents/sdk/README.md", "")],
            {"required": "false", "python_sidecars": "true", "server_package": "true", "dashboard_tests": "false"},
        ),
        (
            [("db/postgres/README.md", "")],
            {"required": "false", "python_sidecars": "true", "server_package": "true", "dashboard_tests": "false"},
        ),
        (
            [("src/mcp_handlers/core.py", "")],
            {"required": "false", "python_sidecars": "true", "server_package": "true", "dashboard_tests": "false"},
        ),
        (
            [("src/services/mcp_transport_service.py", "")],
            {"required": "false", "python_sidecars": "true", "server_package": "true", "dashboard_tests": "false"},
        ),
        (
            [("src/lease_plane/__init__.py", "")],
            {"required": "false", "python_sidecars": "true", "server_package": "true", "dashboard_tests": "false"},
        ),
        (
            [("elixir/lease_plane/lib/unitares_lease_plane/canonicalize.ex", "")],
            {"required": "false", "python_sidecars": "true", "server_package": "true", "dashboard_tests": "false"},
        ),
        # Allowlisted macOS runtime closure, subprocess script, tests, and config force required=true.
        (
            [("README.md", ""), ("src/substrate/peer_attestation.py", "")],
            {"required": "true", "python_sidecars": "true", "server_package": "true", "dashboard_tests": "false"},
        ),
        (
            [("src/uds_listener.py", "")],
            {"required": "true", "python_sidecars": "true", "server_package": "true", "dashboard_tests": "false"},
        ),
        (
            [("agents/sdk/src/unitares_sdk/lease_plane/canonicalize.py", "")],
            {"required": "true", "python_sidecars": "true", "server_package": "true", "dashboard_tests": "false"},
        ),
        (
            [("tests/test_uds_listener.py", "")],
            {"required": "true", "python_sidecars": "false", "server_package": "false", "dashboard_tests": "false"},
        ),
        (
            [("tests/test_macos_scope.py", "")],
            {"required": "true", "python_sidecars": "false", "server_package": "false", "dashboard_tests": "false"},
        ),
        # Ops, dev, client, diagnostics scripts and unrelated tests skip sidecars and wheel
        # smoke (still covered by smoke + all 8 test shards across 3.14/3.15).
        (
            [("scripts/ops/pr-babysitter.sh", ""), ("tests/test_pr_babysitter_queue.py", "")],
            {"required": "false", "python_sidecars": "false", "server_package": "false", "dashboard_tests": "false"},
        ),
        (
            [("scripts/dev/review_gate.py", ""), ("scripts/client/check-skill-freshness.sh", ""), ("scripts/diagnostics/check_doc_drift.py", "")],
            {"required": "false", "python_sidecars": "false", "server_package": "false", "dashboard_tests": "false"},
        ),
        # Scripts and tests exercised by native-bootstrap, sdk-package, or mcp-newest keep
        # python_sidecars=true while still skipping server_package (not packaged in setup.py).
        (
            [("scripts/dev/apply_migrations.py", "")],
            {"required": "false", "python_sidecars": "true", "server_package": "false", "dashboard_tests": "false"},
        ),
        (
            [("scripts/dev/unitares_doctor.py", "")],
            {"required": "false", "python_sidecars": "true", "server_package": "false", "dashboard_tests": "false"},
        ),
        (
            [("scripts/dev/ports_catalog.py", "")],
            {"required": "false", "python_sidecars": "true", "server_package": "false", "dashboard_tests": "false"},
        ),
        (
            [("tests/vectors/effect_payload_canonical.json", "")],
            {"required": "false", "python_sidecars": "true", "server_package": "false", "dashboard_tests": "false"},
        ),
        (
            [("scripts/ops/mcp_agent.py", "")],
            {"required": "false", "python_sidecars": "true", "server_package": "false", "dashboard_tests": "false"},
        ),
        (
            [("scripts/ops/dialectic_canary.py", "")],
            {"required": "false", "python_sidecars": "true", "server_package": "false", "dashboard_tests": "false"},
        ),
        (
            [("scripts/dev/calibration_harness/client_mcp.py", "")],
            {"required": "false", "python_sidecars": "true", "server_package": "false", "dashboard_tests": "false"},
        ),
        (
            [("tests/test_mcp_dependency_canary.py", "")],
            {"required": "false", "python_sidecars": "true", "server_package": "false", "dashboard_tests": "false"},
        ),
        (
            [("tests/helpers/metrics_producer.py", "")],
            {"required": "false", "python_sidecars": "true", "server_package": "false", "dashboard_tests": "false"},
        ),
        # Install/CI harness scripts and root conftest stay fail-closed for both sidecars and wheel.
        (
            [("scripts/install/bootstrap_postgres.sh", "")],
            {"required": "false", "python_sidecars": "true", "server_package": "true", "dashboard_tests": "false"},
        ),
        (
            [("scripts/ci/bootstrap_acceptance.py", "")],
            {"required": "false", "python_sidecars": "true", "server_package": "true", "dashboard_tests": "false"},
        ),
        (
            [("conftest.py", "")],
            {"required": "false", "python_sidecars": "true", "server_package": "true", "dashboard_tests": "false"},
        ),
        (
            [("scripts/unitares", "")],
            {"required": "true", "python_sidecars": "true", "server_package": "true", "dashboard_tests": "false"},
        ),
        (
            [("requirements/full.txt", "")],
            {"required": "true", "python_sidecars": "true", "server_package": "true", "dashboard_tests": "false"},
        ),
        (
            [("pyproject.toml", "")],
            {"required": "true", "python_sidecars": "true", "server_package": "true", "dashboard_tests": "false"},
        ),
        (
            [(".github/workflows/macos-nightly.yml", "")],
            {"required": "true", "python_sidecars": "true", "server_package": "true", "dashboard_tests": "false"},
        ),
        # Workflow edits force every lane, including dashboard.
        (
            [(".github/workflows/tests.yml", "")],
            {"required": "true", "python_sidecars": "true", "server_package": "true", "dashboard_tests": "true"},
        ),
        # Dependency regression script edits skip macOS/sidecars/wheel but force dashboard checks.
        (
            [("scripts/dev/check_dependency_regression.py", "")],
            {"required": "false", "python_sidecars": "false", "server_package": "false", "dashboard_tests": "true"},
        ),
        # Renames count under both names: moving an allowlisted file out still runs macOS.
        (
            [("docs/notes.md", "src/uds_listener.py")],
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


def test_push_scopes_macos_with_allowlist_and_keeps_other_lanes_required(tmp_path):
    (tmp_path / "unrelated").mkdir()
    assert _run_outputs(tmp_path / "unrelated", event="push", files=[("src/mcp_handlers/core.py", "")]) == {
        "required": "false",
        "python_sidecars": "true",
        "server_package": "true",
        "dashboard_tests": "true",
    }
    (tmp_path / "hit").mkdir()
    assert _run_outputs(tmp_path / "hit", event="push", files=[("src/substrate/peer_attestation.py", "")]) == {
        "required": "true",
        "python_sidecars": "true",
        "server_package": "true",
        "dashboard_tests": "true",
    }
    (tmp_path / "rename").mkdir()
    assert _run_outputs(tmp_path / "rename", event="push", files=[("docs/x.md", "scripts/unitares")]) == {
        "required": "true",
        "python_sidecars": "true",
        "server_package": "true",
        "dashboard_tests": "true",
    }


def test_merge_group_and_unverifiable_pushes_fail_closed(tmp_path):
    all_true = {
        "required": "true",
        "python_sidecars": "true",
        "server_package": "true",
        "dashboard_tests": "true",
    }
    cases = [
        ("merge_group", dict(event="merge_group", files=[("README.md", "")])),
        ("workflow_dispatch", dict(event="workflow_dispatch", files=[("README.md", "")])),
        ("zero_before", dict(event="push", files=[("README.md", "")], push_before=ZERO_SHA)),
        ("empty_before", dict(event="push", files=[("README.md", "")], push_before="")),
        ("diverged", dict(event="push", files=[("README.md", "")], compare_status="diverged")),
        ("empty_push", dict(event="push", files=[])),
        ("empty_filename_push", dict(event="push", files=[("", "")])),
        ("truncated_push", dict(event="push", files=[(f"docs/f{i}.md", "") for i in range(300)])),
        ("gh_fail_push", dict(event="push", files=[("README.md", "")], gh_fails=True)),
        ("prev_cancelled", dict(event="push", files=[("README.md", "")], prev_push_runs=[{"status": "completed", "conclusion": "cancelled"}])),
        ("prev_failed", dict(event="push", files=[("README.md", "")], prev_push_runs=[{"status": "completed", "conclusion": "failure"}])),
        ("prev_in_progress", dict(event="push", files=[("README.md", "")], prev_push_runs=[{"status": "in_progress", "conclusion": ""}])),
        ("prev_missing", dict(event="push", files=[("README.md", "")], prev_push_runs=[])),
        ("prev_api_fail", dict(event="push", files=[("README.md", "")], gh_fail_on="/workflows/tests.yml/runs")),
    ]
    for name, kwargs in cases:
        case = tmp_path / name
        case.mkdir()
        assert _run_outputs(case, **kwargs) == all_true, name


def test_an_incomplete_or_unreadable_pr_file_list_fails_closed_for_every_lane(tmp_path):
    all_true = {
        "required": "true",
        "python_sidecars": "true",
        "server_package": "true",
        "dashboard_tests": "true",
    }
    cases = [
        ("short", dict(files=[("README.md", "")], reported=3500)),
        ("failed", dict(files=[("README.md", "")], gh_fails=True)),
        ("empty", dict(files=[], reported=0)),
        ("head_moved_before", dict(files=[("README.md", "")], pr_live_shas=[SHA_A, SHA_A])),
        ("head_moved_during", dict(files=[("README.md", "")], pr_live_shas=[SHA_B, SHA_A])),
        ("head_check_failed", dict(files=[("README.md", "")], gh_fail_on="pulls/1")),
    ]
    for name, kwargs in cases:
        case = tmp_path / name
        case.mkdir()
        assert _run_outputs(case, **kwargs) == all_true, name
    (tmp_path / "empty_filename").mkdir()
    assert _run_outputs(tmp_path / "empty_filename", files=[("", "")])["required"] == "true"


def test_macos_allowlist_covers_selected_target_import_closure(tmp_path):
    """Every file transitively imported by the selected macOS targets must keep required=true."""
    step = _pytest_step(JOBS, "macos-platform")
    assert "--noconftest" in step["run"], "macos-platform must pass --noconftest to avoid tests/conftest.py"
    assert "unset REDIS_SENTINEL_HOSTS" in step["run"]
    assert step["env"]["PYTHON_DOTENV_DISABLED"] == "1"
    assert step["env"]["REDIS_URL"] == "redis://127.0.0.1:1/0"

    targets = _macos_test_targets()
    imported = sorted(_transitive_repo_imports_for_targets(targets))
    assert "conftest.py" not in imported and "tests/conftest.py" not in imported
    assert "src/lease_plane/__init__.py" not in imported
    assert "src/services/mcp_transport_service.py" not in imported
    assert "agents/sdk/src/unitares_sdk/lease_plane/canonicalize.py" in imported
    assert "src/http_routes/dashboard_paths.py" in imported
    assert "src/http_routes/dashboard.py" not in imported
    assert "src/dashboard_auth.py" not in imported
    assert "src/substrate/peer_attestation.py" in imported
    assert "src/uds_listener.py" in imported
    assert len(imported) < 40, f"macOS closure regressed: {len(imported)} files: {imported}"

    case_dir = tmp_path / "case"
    case_dir.mkdir()
    for rel in (*imported, "scripts/unitares"):
        assert _run(case_dir, files=[(rel, "")]) == "true", (
            f"macos-scope erroneously skipped {rel}, which is in the macOS target closure"
        )


def test_every_darwin_skip_is_selected_in_macos_platform():
    selected = set(_macos_test_targets())
    selected_files = {t for t in selected if "::" not in t}
    discovered = _darwin_skip_nodeids()
    assert "tests/test_unitares_cli_script.py::test_install_commands_refuse_a_launchd_install" in discovered
    for nodeid in sorted(discovered):
        file_part = nodeid.split("::", 1)[0]
        assert nodeid in selected or file_part in selected_files or nodeid in KNOWN_UNCOVERED_MACOS_TESTS, (
            f"macOS-guarded test {nodeid} is not selected by macos-platform in tests.yml"
        )


def test_macos_nightly_matches_tests_yml():
    assert NIGHTLY[True]["schedule"]
    assert "workflow_dispatch" in NIGHTLY[True]
    assert NIGHTLY["permissions"] == {"contents": "read"}
    tests_step = _pytest_step(JOBS, "macos-platform")
    nightly_steps = _pytest_steps(NIGHTLY["jobs"], "macos-platform")
    assert len(nightly_steps) >= 2, "macos-nightly.yml must run both lightweight and full-stack macOS steps"
    nightly_step = nightly_steps[0]
    assert _pytest_targets(nightly_step) == _pytest_targets(tests_step)
    for step in nightly_steps:
        assert "--noconftest" in step["run"]
        assert "unset REDIS_SENTINEL_HOSTS" in step["run"]
        assert "grep -q '^SKIPPED'" in step["run"]
        assert step["env"] == tests_step["env"]
    assert NIGHTLY["jobs"]["macos-platform"]["runs-on"] == JOBS["macos-platform"]["runs-on"]

    nightly_targets: set[str] = set()
    for step in nightly_steps:
        nightly_targets.update(_pytest_targets(step))
    nightly_files = {t for t in nightly_targets if "::" not in t}
    for nodeid in sorted(_darwin_skip_nodeids()):
        file_part = nodeid.split("::", 1)[0]
        assert nodeid in nightly_targets or file_part in nightly_files, (
            f"macOS-guarded test {nodeid} is missing from macos-nightly.yml"
        )
    for nodeid in sorted(KNOWN_UNCOVERED_MACOS_TESTS):
        assert nodeid in nightly_targets, (
            f"nightly-only integration test {nodeid} is missing from macos-nightly.yml"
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
    assert "github.event" not in _scope_script()


def test_python_sidecar_and_server_package_scope_covers_runtime_closures(tmp_path):
    """Sidecar and server-package isolation must never skip files those jobs read."""
    # 1. Every injection call site checked by tests/test_mcp_dependency_canary.py
    canary_src = (ROOT / "tests/test_mcp_dependency_canary.py").read_text(encoding="utf-8")
    canary_tree = ast.parse(canary_src, filename="tests/test_mcp_dependency_canary.py")
    injection_sites: tuple[str, ...] = ()
    for node in canary_tree.body:
        if isinstance(node, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == "_INJECTION_CALL_SITES" for t in node.targets
        ):
            injection_sites = ast.literal_eval(node.value)
            break
    assert injection_sites, "could not parse _INJECTION_CALL_SITES from test_mcp_dependency_canary.py"

    # 2. Full transitive import closure of mcp-newest pytest target files + conftests
    mcp_targets = _pytest_targets(_pytest_step(JOBS, "mcp-newest"))
    mcp_files = tuple(dict.fromkeys(t.split("::", 1)[0] for t in mcp_targets))
    mcp_closure = _transitive_repo_imports_for_targets(("conftest.py", "tests/conftest.py", *mcp_files))
    mcp_tests_and_scripts = sorted(
        rel for rel in mcp_closure if rel.startswith(("tests/", "scripts/", "conftest"))
    )
    assert "tests/test_mcp_dependency_canary.py" in mcp_tests_and_scripts
    assert "tests/helpers/metrics_producer.py" in mcp_tests_and_scripts

    # 3. Every scripts/... file invoked by native-bootstrap acceptance plus runtime opens
    # of scripts/dev/apply_migrations.py (catches sibling/importlib loads like unitares_doctor.py
    # and ports_catalog.py) and agents/sdk/tests collection (catches tests/vectors/* fixtures).
    bootstrap_scripts = set()
    for rel_src in ("scripts/ci/bootstrap_acceptance.py", "scripts/install/bootstrap_postgres.sh"):
        text = (ROOT / rel_src).read_text(encoding="utf-8")
        bootstrap_scripts.update(re.findall(r"scripts/[A-Za-z0-9_./-]+\.(?:py|sh)", text))
    assert "scripts/dev/apply_migrations.py" in bootstrap_scripts
    assert "scripts/install/bootstrap_postgres.sh" in bootstrap_scripts

    audit_probe = subprocess.run(
        [
            sys.executable,
            "-c",
            """
import json, pathlib, runpy, sys
root = pathlib.Path(sys.argv[1]).resolve()
opened = set()

def record(path_arg):
    if not isinstance(path_arg, (str, bytes, pathlib.Path)):
        return
    try:
        raw = path_arg.decode() if isinstance(path_arg, bytes) else str(path_arg)
        p = pathlib.Path(raw).resolve()
        rel = p.relative_to(root).as_posix()
    except Exception:
        return
    if "/__pycache__/" in rel:
        # Map __pycache__/foo.cpython-314.pyc back to its source .py file.
        parts = pathlib.Path(rel).parts
        idx = parts.index("__pycache__")
        stem = parts[idx + 1].split(".", 1)[0] + ".py"
        rel = pathlib.Path(*parts[:idx], stem).as_posix()
    if rel.startswith(("scripts/", "tests/", "conftest")):
        opened.add(rel)

sys.addaudithook(lambda ev, args: record(args[0]) if ev == "open" and args else None)
sys.path.insert(0, str(root / "scripts" / "dev"))
sys.argv = [str(root / "scripts/dev/apply_migrations.py"), "--help"]
try:
    runpy.run_path(str(root / "scripts/dev/apply_migrations.py"), run_name="__main__")
except SystemExit:
    pass
import pytest
rc = pytest.main(["agents/sdk/tests", "--collect-only", "--noconftest", "-q", "-p", "no:cacheprovider"])
if rc != 0:
    sys.exit(rc)
print(json.dumps(sorted(opened)))
""",
            str(ROOT),
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    runtime_opened = set(json.loads(audit_probe.stdout.splitlines()[-1]))
    assert "scripts/dev/unitares_doctor.py" in runtime_opened
    assert "scripts/dev/ports_catalog.py" in runtime_opened
    assert "tests/vectors/effect_payload_canonical.json" in runtime_opened

    case_dir = tmp_path / "sidecars"
    case_dir.mkdir()
    for rel in sorted({*injection_sites, *mcp_tests_and_scripts, *bootstrap_scripts, *runtime_opened}):
        outputs = _run_outputs(case_dir, files=[(rel, "")])
        assert outputs["python_sidecars"] == "true", (
            f"macos-scope erroneously skipped python_sidecars for {rel}"
        )

    # 4. Every tree packaged by setup.py must keep server_package=true
    setup_tree = ast.parse((ROOT / "setup.py").read_text(encoding="utf-8"), filename="setup.py")
    server_trees: tuple[str, ...] = ()
    for node in setup_tree.body:
        if isinstance(node, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == "SERVER_TREES" for t in node.targets
        ):
            server_trees = ast.literal_eval(node.value)
            break
    assert server_trees, "could not parse SERVER_TREES from setup.py"
    wheel_samples = [
        *(f"{tree}/sentinel.py" for tree in server_trees),
        "unitares/cli.py",
        "agents/sdk/src/unitares_sdk/workspace.py",
        "agents/sdk/src/unitares_sdk/studies.py",
        "agents/sdk/src/unitares_sdk/registry.py",
        "agents/sdk/src/unitares_sdk/workspace_agent.py",
        "setup.py",
        "pyproject.toml",
        "VERSION",
        "constraints.txt",
    ]
    pkg_dir = tmp_path / "pkg"
    pkg_dir.mkdir()
    for rel in wheel_samples:
        outputs = _run_outputs(pkg_dir, files=[(rel, "")])
        assert outputs["server_package"] == "true", (
            f"macos-scope erroneously skipped server_package for {rel}"
        )
