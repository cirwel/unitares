"""Scheduled audits must find *their own* ci-finding issue, not a neighbour's.

Each audit workflow reuses one open issue per finding, located with
``gh issue list --label ci-finding --search '<fingerprint> in:body'``. That
search is full-text, so it also returns any other open ci-finding issue whose
body merely mentions the fingerprint word (the distribution-surfaces report
names ``sdk-release-sync.yml``; the stranded-work audit lists branch names).
Taking ``.[0]`` of that result posted the SDK release drift onto unrelated,
soon-closed issues for weeks, and the "resolved" step could close a different
audit's issue. Only an issue carrying the exact
``<!-- finding-fingerprint: X -->`` marker belongs to the workflow.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
WORKFLOW_DIR = REPO_ROOT / ".github" / "workflows"
SEARCH = re.compile(r"--search '(?P<term>[\w-]+) in:body'")
MARKER = re.compile(r"^\s*marker='(?P<marker><!-- finding-fingerprint: [\w-]+ -->)'\s*$", re.M)


def _lookup_commands() -> list[tuple[str, str, str, str]]:
    """(workflow, step, marker, existing=... command) for every fuzzy issue lookup."""
    found = []
    for workflow in sorted(WORKFLOW_DIR.glob("*.yml")):
        doc = yaml.safe_load(workflow.read_text(encoding="utf-8"))
        for job in (doc.get("jobs") or {}).values():
            for step in job.get("steps") or []:
                script = step.get("run") or ""
                lines = script.splitlines()
                for i, line in enumerate(lines):
                    if "gh issue list" not in line or "existing=$(" not in line:
                        continue
                    command = [line]
                    while command[-1].rstrip().endswith("\\"):
                        i += 1
                        command.append(lines[i])
                    text = "\n".join(command)
                    if not SEARCH.search(text):
                        continue
                    marker = MARKER.search(script)
                    found.append(
                        (
                            workflow.name,
                            step.get("name", "?"),
                            marker.group("marker") if marker else "",
                            text,
                        )
                    )
    return found


LOOKUPS = _lookup_commands()


def test_lookups_are_discovered():
    names = {workflow for workflow, *_ in LOOKUPS}
    assert {
        "sdk-release-sync.yml",
        "server-release-sync.yml",
        "stranded-work.yml",
        "positioning-surfaces.yml",
    } <= names


@pytest.mark.parametrize(
    "workflow,step,marker,command", LOOKUPS, ids=[f"{w}:{s}" for w, s, *_ in LOOKUPS]
)
def test_fuzzy_issue_search_is_narrowed_to_the_exact_marker(workflow, step, marker, command):
    term = SEARCH.search(command).group("term")
    assert marker == f"<!-- finding-fingerprint: {term} -->", (
        f"{workflow} / {step}: the step must define marker= for '{term}' itself "
        "(each step runs in its own shell)"
    )
    assert 'contains(\\"$marker\\")' in command, (
        f"{workflow} / {step}: filter the '{term} in:body' search results by the "
        "exact marker; the full-text search also returns other audits' issues"
    )


@pytest.mark.skipif(
    not (shutil.which("jq") and shutil.which("bash")), reason="needs bash and jq"
)
@pytest.mark.parametrize(
    "workflow,step,marker,command", LOOKUPS, ids=[f"{w}:{s}" for w, s, *_ in LOOKUPS]
)
def test_lookup_skips_a_foreign_issue_that_mentions_the_fingerprint(
    tmp_path, workflow, step, marker, command
):
    term = SEARCH.search(command).group("term")
    foreign = {
        "number": 101,
        "body": "<!-- finding-fingerprint: some-other-audit -->\n"
        f"delegated to .github/workflows/{term}.yml",
    }
    ours = {"number": 202, "body": f"{marker}\nthe real finding"}

    # Stub gh: emit the fixture issue list and apply --jq the way gh does.
    stub = tmp_path / "gh"
    stub.write_text(
        "#!/usr/bin/env bash\n"
        'expr=""\n'
        'while [ $# -gt 0 ]; do [ "$1" = --jq ] && expr="$2"; shift; done\n'
        'jq -r "$expr" "$FIXTURE"\n'
    )
    stub.chmod(0o755)
    script = f"marker='{marker}'\n{command}\nprintf '%s' \"$existing\"\n"

    def lookup(issues: list[dict]) -> str:
        fixture = tmp_path / "issues.json"
        fixture.write_text(json.dumps(issues))
        result = subprocess.run(
            ["bash", "-c", script],
            env={"PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}", "FIXTURE": str(fixture)},
            capture_output=True,
            text=True,
            check=True,
        )
        return result.stdout

    assert lookup([foreign, ours]) == "202"
    assert lookup([foreign]) == ""
    assert lookup([]) == ""
