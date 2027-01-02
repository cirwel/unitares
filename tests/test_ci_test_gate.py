"""Regression tests for CI/local pytest gate parity."""

from __future__ import annotations

import importlib.util
import json
import os
import re
import subprocess
import sys
from collections import Counter
from pathlib import Path

import pytest
import yaml


PROJECT_ROOT = Path(__file__).resolve().parents[1]
MIN_COVERAGE_FLOOR = 75


def _coverage_floor(text: str) -> int:
    match = re.search(r"--(?:cov-)?fail-under=(\d+)", text)
    assert match, "coverage gate must declare --cov-fail-under"
    return int(match.group(1))


def _assert_shard_partition(workflow: dict, root: Path) -> None:
    """Execute CI's selector: a second Python routing map can drift from Bash."""
    job = workflow["jobs"]["test_shard"]
    run = next(
        step["run"] for step in job["steps"]
        if 'case "${{ matrix.shard }}" in' in step.get("run", "")
    )
    selector, separator, _ = run.partition("\ncovargs=()")
    assert separator, "cannot isolate the workflow's target selection"
    selector = selector.replace("${{ matrix.shard }}", "$CI_SHARD")
    selected: Counter[Path] = Counter()
    for shard in job["strategy"]["matrix"]["shard"]:
        result = subprocess.run(
            ["bash", "-euo", "pipefail", "-c",
             selector + '\nprintf \'%s\\0\' "${targets[@]}"'],
            cwd=root,
            env={**os.environ, "CI_SHARD": shard},
            capture_output=True,
            check=True,
        )
        targets = [root / path.decode() for path in result.stdout.split(b"\0") if path]
        assert targets, f"empty shard: {shard}"
        for target in targets:
            assert target.exists(), f"unmatched shard target: {target}"
            files = target.rglob("*.py") if target.is_dir() else [target]
            selected.update(path for path in files if _is_test_file(path))
    expected = {
        path for directory in (root / "tests", root / "agents")
        for path in directory.rglob("*.py") if _is_test_file(path)
    }
    missing = expected - selected.keys()
    duplicate = {path: count for path, count in selected.items() if count != 1}
    extra = selected.keys() - expected
    assert not (missing or duplicate or extra), (
        f"invalid shard partition: missing={missing}, duplicate={duplicate}, extra={extra}"
    )


def _is_test_file(path: Path) -> bool:
    return path.name.startswith("test_") or path.name.endswith("_test.py")


def test_github_full_test_jobs_cover_every_test_file() -> None:
    workflow = (PROJECT_ROOT / ".github" / "workflows" / "tests.yml").read_text(
        encoding="utf-8"
    )

    shard_job = workflow.split("\n  test_shard:", 1)[1].split("\n  test:", 1)[0]
    assert "needs: smoke" not in shard_job
    assert "timeout-minutes: 20" in shard_job
    assert (
        "shard: [tests-a-d, tests-e-k, tests-l-r, tests-s-z-and-agents]" in shard_job
    )
    assert '--health-cmd "pg_isready -U postgres"' in shard_job
    assert "python scripts/ci/run_shard_parallel.py" in shard_job
    assert '--targets "${targets[@]}" --' in shard_job
    assert '-q -ra "${covargs[@]}"' in shard_job
    assert "--cov=src --cov=agents/sdk/src/unitares_sdk --cov=agents" in shard_job

    _assert_shard_partition(yaml.safe_load(workflow), PROJECT_ROOT)

    assert "name: test (3.12)" in workflow
    assert "needs: [test_shard, macos-scope, macos-platform, native-bootstrap]" in workflow
    assert (
        "needs.native-bootstrap.result != 'success' && !(needs.macos-scope.outputs.python_sidecars == 'false'"
        " && needs.native-bootstrap.result == 'skipped')"
    ) in workflow
    assert "uses: ./.github/workflows/native-bootstrap.yml" in workflow
    assert "needs: resolve-native-bootstrap-image" in workflow
    assert "version=\"$(tr -d '[:space:]' < PUBLISHED_VERSION)\"" in workflow
    assert "postgres-image: ${{ needs.resolve-native-bootstrap-image.outputs.postgres-image }}" in workflow
    assert "needs.test_shard.result != 'success'" in workflow
    assert (
        "needs.macos-platform.result != 'success' && !(needs.macos-scope.outputs.required == 'false'"
        " && needs.macos-platform.result == 'skipped')"
    ) in workflow
    assert "needs.macos-scope.result != 'success'" in workflow
    assert "python -m coverage combine coverage-data" in workflow
    assert "cancel-in-progress: true" in workflow
    assert _coverage_floor(workflow) >= MIN_COVERAGE_FLOOR


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("test_[a-d]*.py", "test_[a-c]*.py"),  # drop d
        ("test_[e-k]*.py", "test_[d-k]*.py"),  # repeat d
        (" agents/ tests/*/", " agents/"),  # drop nested tests
        (" agents/ tests/*/", " tests/*/"),  # drop agents
        (" tests/smoke_test.py", ""),
        (" tests/test_pr_babysitter_queue.py)", ")"),  # drop moved file
        ('[[ "$file" == tests/test_pr_babysitter_queue.py ]] || ', ""),  # duplicate
    ],
)
def test_shard_partition_rejects_omissions_and_overlap(tmp_path, old, new):
    # Include every letter and both recursive roots, independent of which
    # files happen to exist today. The same executable selector checks both.
    files = [f"tests/test_{letter}.py" for letter in "abcdefghijklmnopqrstuvwxyz"]
    files += ["tests/nested/test_example.py", "agents/example/example_test.py",
              "tests/smoke_test.py", "tests/test_pr_babysitter_queue.py"]
    for relative in files:
        path = tmp_path / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
    text = (PROJECT_ROOT / ".github/workflows/tests.yml").read_text()
    _assert_shard_partition(yaml.safe_load(text), tmp_path)
    assert old in text
    with pytest.raises(AssertionError, match="invalid shard partition"):
        _assert_shard_partition(yaml.safe_load(text.replace(old, new)), tmp_path)


def test_local_test_entrypoints_keep_realistic_coverage_floor() -> None:
    makefile = (PROJECT_ROOT / "Makefile").read_text(encoding="utf-8")
    test_cache = (PROJECT_ROOT / "scripts" / "dev" / "test-cache.sh").read_text(
        encoding="utf-8"
    )

    assert _coverage_floor(makefile) >= MIN_COVERAGE_FLOOR
    assert _coverage_floor(test_cache) >= MIN_COVERAGE_FLOOR


# --- Interpreter contract (2026-09-02) -------------------------------------
#
# Until 2026-09-02 the pytest suite ran on Python 3.12 only while production
# (the LaunchAgent, the Docker base image, the launchd automations, and the
# local pre-push hook's `python3`) ran 3.14. These tests pin the contract
# between pyproject's requires-python floor, the `# production-python:` marker
# in constraints.txt, the Dockerfile, the scripts/ops templates, and the
# test_shard matrix, and they sabotage copies of each input to prove the
# checker that enforces it in the smoke job fails closed rather than passing
# while proving nothing. The 3.14 floor keeps the coverage leg as newer
# interpreters join the compatibility matrix. The sabotage cases below use an
# interpreter that is neither floor nor production, so they cannot pass by
# coinciding with one of them.

OTHER_INTERPRETER = "3.13"

CHECKER_PATH = PROJECT_ROOT / "scripts" / "diagnostics" / "check_ci_python_matrix_sync.py"
WORKFLOW_PATH = PROJECT_ROOT / ".github" / "workflows" / "tests.yml"
MATRIX_LIST_RE = re.compile(r"python-version:\s*\[([^\]]+)\]")


@pytest.fixture(scope="module")
def checker():
    spec = importlib.util.spec_from_file_location("check_ci_python_matrix_sync", CHECKER_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _shard_job(workflow: str) -> str:
    return workflow.split("\n  test_shard:", 1)[1].split("\n  test:", 1)[0]


def _render(version: tuple[int, int]) -> str:
    return f"{version[0]}.{version[1]}"


def _with_replacement(tmp_path: Path, source: Path, old: str, new: str) -> Path:
    text = source.read_text(encoding="utf-8")
    assert text.count(old) == 1, f"{source.name}: expected one occurrence of {old!r}"
    copy = tmp_path / source.name
    copy.write_text(text.replace(old, new), encoding="utf-8")
    return copy


def test_interpreter_contract_holds_on_the_real_tree(checker):
    floor = checker._read_requires_python()
    production = checker._read_production_python()
    matrix = checker._read_ci_matrix_versions()

    assert production >= floor
    assert floor in matrix
    assert production in matrix
    assert checker._read_dockerfile_python() == production
    assert all(v == production for v in checker._read_template_pythons().values())
    assert checker.main() == 0


def test_every_matrix_version_is_a_declared_classifier(checker):
    pyproject = (PROJECT_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    for version in checker._read_ci_matrix_versions():
        assert f'"Programming Language :: Python :: {_render(version)}"' in pyproject


def test_shard_legs_stay_distinguishable_and_the_floor_keeps_its_leg(checker):
    workflow_text = WORKFLOW_PATH.read_text(encoding="utf-8")
    workflow = yaml.safe_load(workflow_text)
    shard_job = _shard_job(workflow_text)
    floor = _render(checker._read_requires_python())

    # Both interpreter layouts emit per-leg artifacts, so every artifact
    # carries the interpreter: upload-artifact refuses duplicate names.
    assert "name: test shard (${{ matrix.python-version }}, ${{ matrix.shard }})" in shard_job
    assert "COVERAGE_FILE: .coverage.${{ matrix.python-version }}.${{ matrix.shard }}" in shard_job
    assert "name: coverage-data-${{ matrix.python-version }}-${{ matrix.shard }}" in shard_job
    assert "path: .coverage.${{ matrix.python-version }}.${{ matrix.shard }}" in shard_job

    # The coverage floor is measured on the floor interpreter only, so adding
    # interpreters cannot change what the floor means.
    assert workflow["jobs"]["test_shard"]["env"]["COVERAGE_LEG"] == floor
    assert workflow["jobs"]["test"]["env"]["COVERAGE_LEG"] == floor
    assert 'if [ "${{ matrix.python-version }}" = "$COVERAGE_LEG" ]' in shard_job
    assert "if: ${{ always() && matrix.python-version == env.COVERAGE_LEG }}" in shard_job
    assert "pattern: coverage-data-${{ env.COVERAGE_LEG }}-*" in workflow_text

    # The aggregator checks every leg's latest execution across attempts, so
    # count the expanded matrix rather than trusting a hand-maintained number.
    matrix = workflow["jobs"]["test_shard"]["strategy"]["matrix"]
    expanded = [
        {"python-version": version, "shard": shard}
        for version in matrix["python-version"]
        for shard in matrix["shard"]
    ]
    for excluded in matrix.get("exclude", []):
        matches = [leg for leg in expanded if excluded.items() <= leg.items()]
        assert len(matches) == 1, f"matrix exclusion must match one leg: {excluded}"
        expanded.remove(matches[0])
    for included in matrix.get("include", []):
        assert included not in expanded, f"matrix include duplicates a leg: {included}"
        expanded.append(included)
    legs_by_version = {
        version: {
            leg["shard"]
            for leg in expanded
            if leg["python-version"] == version
        }
        for version in matrix["python-version"]
    }
    assert floor in legs_by_version
    assert all(shards == set(matrix["shard"]) for shards in legs_by_version.values())
    assert len(expanded) == len(matrix["python-version"]) * len(matrix["shard"])
    expected_names = sorted(
        f"test shard ({leg['python-version']}, {leg['shard']})" for leg in expanded
    )
    test_job = workflow["jobs"]["test"]
    assert sorted(test_job["env"]["EXPECTED_SHARD_LEGS"].splitlines()) == expected_names
    assert test_job["permissions"]["actions"] == "read"
    api_steps = [
        step for step in test_job["steps"]
        if "filter=latest" in str(step.get("run", "")) and 'startswith("test shard (")' in str(step.get("run", ""))
    ]
    assert len(api_steps) == 1
    api_script = api_steps[0]["run"]
    assert "$EXPECTED_SHARD_LEGS" in api_script
    assert "max_attempts=36" in api_script
    assert 'if [ "$attempt" -ge "$max_attempts" ]' in api_script
    assert "attempt=$((attempt + 1))" in api_script
    assert "sleep 5" in api_script


_GATE_SHARDS = ("tests-a-d", "tests-e-k", "tests-l-r", "tests-s-z-and-agents")


def _gate_responses(versions, case):
    rows = [
        f"success\ttest shard ({version}, {shard})\n"
        for version in versions for shard in _GATE_SHARDS
    ]
    # In the dual-interpreter cases, target 3.15 rather than accidentally
    # proving only that the established coverage leg is required.
    target = len(rows) - len(_GATE_SHARDS)
    success = "".join(rows)
    missing = "".join(rows[:target] + rows[target + 1:])
    lagging_rows = rows.copy()
    lagging_rows[target] = lagging_rows[target].replace("success", "null", 1)
    lagging = "".join(lagging_rows)
    if case in {"failure", "cancelled", "skipped"}:
        failed = rows.copy()
        failed[target] = failed[target].replace("success", case, 1)
        return [(0, "".join(failed))]
    if case == "lag-does-not-mask-failure":
        lagging_rows[-1] = lagging_rows[-1].replace("success", "cancelled", 1)
        return [(0, "".join(lagging_rows))]
    if case == "duplicate-masks-missing":
        return [(0, missing + rows[-1])]
    if case == "unexpected-interpreter":
        unexpected = rows.copy()
        unexpected[target] = unexpected[target].replace(versions[-1], "3.99", 1)
        return [(0, "".join(unexpected))]
    if case == "unexpected-shard":
        unexpected = rows.copy()
        unexpected[target] = unexpected[target].replace("tests-a-d", "tests-unknown", 1)
        return [(0, "".join(unexpected))]
    return {
        "all-pass": [(0, success)],
        "api-recovers": [(1, ""), (0, success)],
        "incomplete-then-api-error-then-recovery": [(0, missing), (1, ""), (0, success)],
        # A paginated read can emit valid-looking rows before a later page fails.
        "failed-read-with-output": [(1, success)],
        "missing-shard": [(0, missing)],
        "shared-retry-budget": [(0, missing), (1, "")],
        # More than the old twelve-read lag budget, then the complete truth.
        "api-lag-then-success": [(0, lagging)] * 20 + [(0, success)],
        "lag-never-clears": [(0, lagging)],
        # filter=latest includes previously completed legs beside the one that
        # was just rerun. Their order and original attempt do not affect success.
        "partial-rerun-latest": [(0, "".join(reversed(rows)))],
    }[case]


@pytest.mark.parametrize("versions", [("3.14",), ("3.14", "3.15")], ids=["floor", "floor-and-new"])
@pytest.mark.parametrize(
    ("case", "passes", "attempts"),
    [
        ("all-pass", True, 1),
        ("api-recovers", True, 2),
        ("incomplete-then-api-error-then-recovery", True, 3),
        ("failed-read-with-output", False, 36),
        ("failure", False, 1),
        ("cancelled", False, 1),
        ("skipped", False, 1),
        ("lag-does-not-mask-failure", False, 1),
        ("missing-shard", False, 36),
        ("shared-retry-budget", False, 36),
        ("api-lag-then-success", True, 21),
        ("lag-never-clears", False, 36),
        ("duplicate-masks-missing", False, 1),
        ("unexpected-interpreter", False, 1),
        ("unexpected-shard", False, 1),
        ("partial-rerun-latest", True, 1),
    ],
)
def test_shard_gate_retries_without_accepting_failed_reads(
    tmp_path, versions, case, passes, attempts
):
    workflow = yaml.safe_load(WORKFLOW_PATH.read_text())
    step = next(
        step
        for step in workflow["jobs"]["test"]["steps"]
        if step["name"] == "Require every shard leg of this run to pass"
    )
    script = step["run"].replace("${{ github.repository }}", "test/repo")
    script = script.replace("${{ github.run_id }}", "123")
    responses_file = tmp_path / "responses.json"
    responses_file.write_text(json.dumps(_gate_responses(versions, case)))
    attempts_file = tmp_path / "attempts"
    sleeps_file = tmp_path / "sleeps"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    gh = bin_dir / "gh"
    gh.write_text(f"#!{sys.executable}\n" + """import json
import os
import sys
from pathlib import Path

# A partial rerun must query each job's latest execution across attempts.
assert sys.argv[1:3] == ["api", "--paginate"]
assert sys.argv[3] == "repos/test/repo/actions/runs/123/jobs?filter=latest&per_page=100"
assert "run_attempt" not in " ".join(sys.argv)
counter = Path(os.environ["GATE_TEST_ATTEMPTS"])
attempt = int(counter.read_text()) if counter.exists() else 0
responses = json.loads(Path(os.environ["GATE_TEST_RESPONSES"]).read_text())
status, output = responses[min(attempt, len(responses) - 1)]
counter.write_text(str(attempt + 1))
sys.stdout.write(output)
if status:
    print("gh: Server Error (HTTP 502)", file=sys.stderr)
sys.exit(status)
""")
    gh.chmod(0o755)
    sleep = bin_dir / "sleep"
    sleep.write_text('#!/bin/sh\nprintf "%s\\n" "$1" >> "$GATE_TEST_SLEEPS"\n')
    sleep.chmod(0o755)
    env = {
        **os.environ,
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        # Match the trailing newline retained by YAML's block scalar.
        "EXPECTED_SHARD_LEGS": "\n".join(
            f"test shard ({version}, {shard})"
            for version in versions for shard in _GATE_SHARDS
        ) + "\n",
        "GATE_TEST_RESPONSES": str(responses_file),
        "GATE_TEST_ATTEMPTS": str(attempts_file),
        "GATE_TEST_SLEEPS": str(sleeps_file),
    }
    # Match Actions' fail-fast shell; omitting -e would hide the original bug.
    result = subprocess.run(
        ["bash", "-e", "-c", script],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert (result.returncode == 0) is passes, result.stdout + result.stderr
    assert int(attempts_file.read_text()) == attempts
    sleeps = sleeps_file.read_text().splitlines() if sleeps_file.exists() else []
    assert sleeps == ["5"] * (attempts - 1)


def test_checker_accepts_an_annotated_marker(checker, tmp_path, monkeypatch):
    production = _render(checker._read_production_python())
    annotated = _with_replacement(
        tmp_path,
        checker.CONSTRAINTS_PATH,
        f"# production-python: {production}\n",
        f"# production-python: {production}  # bumped with the 2026-09-02 deploy\n",
    )
    monkeypatch.setattr(checker, "CONSTRAINTS_PATH", annotated)
    assert checker._read_production_python() == checker._parse_version_tuple(production)
    assert checker.main() == 0


@pytest.mark.parametrize("sabotage", [
    "marker_missing",
    "matrix_omits_production",
    "setup_python_ignores_matrix",
    "decoy_list_in_another_job",
    "dockerfile_disagrees",
    "template_disagrees",
])
def test_checker_fails_closed_under_sabotage(checker, tmp_path, monkeypatch, capsys, sabotage):
    production = checker._read_production_python()
    tag = _render(production)
    floor = _render(checker._read_requires_python())
    workflow_text = WORKFLOW_PATH.read_text(encoding="utf-8")

    def _matrix_without_production(match: re.Match[str]) -> str:
        entries = [entry.strip() for entry in match.group(1).split(",")]
        kept = [entry for entry in entries if entry.strip("'\"") != tag]
        return "python-version: [" + ", ".join(kept) + "]"

    if sabotage == "marker_missing":
        path = tmp_path / "constraints.txt"
        path.write_text(
            re.sub(r"^#\s*production-python:.*$", "", checker.CONSTRAINTS_PATH.read_text(encoding="utf-8"), flags=re.M),
            encoding="utf-8",
        )
        monkeypatch.setattr(checker, "CONSTRAINTS_PATH", path)
    elif sabotage == "matrix_omits_production":
        text = MATRIX_LIST_RE.sub(_matrix_without_production, workflow_text, count=1)
        assert text != workflow_text
        path = tmp_path / "tests.yml"; path.write_text(text, encoding="utf-8")
        monkeypatch.setattr(checker, "TEST_WORKFLOW_PATH", path)
    elif sabotage == "setup_python_ignores_matrix":
        # The matrix still reads as covered, but every leg would run a literal.
        path = _with_replacement(
            tmp_path, WORKFLOW_PATH,
            "        python-version: ${{ matrix.python-version }}\n",
            f"        python-version: '{OTHER_INTERPRETER}'\n",
        )
        monkeypatch.setattr(checker, "TEST_WORKFLOW_PATH", path)
    elif sabotage == "decoy_list_in_another_job":
        # A bracketed list in the smoke job must not stand in for the shard matrix.
        text = MATRIX_LIST_RE.sub(_matrix_without_production, workflow_text, count=1)
        assert f"    - name: Set up Python {tag}\n" in text
        text = text.replace(
            f"    - name: Set up Python {tag}\n",
            f"    # python-version: ['{floor}', '{tag}']\n    - name: Set up Python {tag}\n",
            1,
        )
        path = tmp_path / "tests.yml"; path.write_text(text, encoding="utf-8")
        monkeypatch.setattr(checker, "TEST_WORKFLOW_PATH", path)
    elif sabotage == "dockerfile_disagrees":
        path = tmp_path / "Dockerfile"
        path.write_text(f"FROM python:{OTHER_INTERPRETER}-slim@sha256:0000\n", encoding="utf-8")
        monkeypatch.setattr(checker, "DOCKERFILE_PATH", path)
    elif sabotage == "template_disagrees":
        templates = tmp_path / "ops"; templates.mkdir()
        (templates / "com.example.plist.template").write_text(
            f"<string>/Library/Frameworks/Python.framework/Versions/{OTHER_INTERPRETER}/bin/python3</string>\n",
            encoding="utf-8",
        )
        monkeypatch.setattr(checker, "OPS_TEMPLATES_DIR", templates)

    assert checker.main() == 1
    assert "❌" in capsys.readouterr().out


def test_smoke_job_pins_depth2_and_fail_closed_merged_skill_freshness():
    workflow = yaml.safe_load(WORKFLOW_PATH.read_text(encoding="utf-8"))
    smoke = workflow["jobs"]["smoke"]
    checkout = next(s for s in smoke["steps"] if str(s.get("uses", "")).startswith("actions/checkout@"))
    assert checkout.get("with", {}).get("fetch-depth") == 2

    freshness = next(
        s for s in smoke["steps"] if "check-skill-freshness.sh" in str(s.get("run", ""))
    )
    run_text = freshness["run"]
    assert "check-skill-freshness.sh --merged-with HEAD^1" in run_text
    assert "else" not in run_text

    # Shard legs do not run skill freshness and should not pay for depth-2 checkouts.
    shard = workflow["jobs"]["test_shard"]
    shard_checkout = next(
        s for s in shard["steps"] if str(s.get("uses", "")).startswith("actions/checkout@")
    )
    assert "fetch-depth" not in shard_checkout.get("with", {})
