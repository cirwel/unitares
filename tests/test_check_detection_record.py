"""A fix PR records who noticed the defect it fixes (scripts/dev/check_detection_record.py)."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from scripts.dev import check_detection_record as cdr

SCRIPT = Path(__file__).resolve().parent.parent / "scripts/dev/check_detection_record.py"
AGENT = "11111111-2222-4333-8444-555555555555"
BLOCK = (
    "Defect-in: #2831\n"
    "Detected-by: operator\n"
    "Detection-trigger: unprompted\n"
    "Detected-at: 2026-11-04\n"
    "Detection-record: none\n"
)
SIG = f"\nModel: gpt-5\nUNITARES agent: {AGENT}\n"


def test_a_pr_that_is_not_a_fix_needs_no_record():
    assert cdr.problems("Classification: capability\n" + SIG) == []
    assert cdr.problems("No classification at all.\n" + SIG) == []


def test_a_capability_that_quotes_fix_is_still_a_capability():
    # Same rule as the babysitter's readiness route: every stated classification must be fix.
    assert cdr.problems("Classification: capability\nnot `Classification: fix`\n") == []


def test_a_fix_without_the_block_names_every_missing_field():
    found = cdr.problems("Classification: fix\n" + SIG)
    assert len(found) == len(cdr.REQUIRED)
    assert all("missing" in p for p in found)


def test_a_complete_block_passes():
    assert cdr.problems("Classification: fix\n\n" + BLOCK + SIG) == []


def test_unknown_is_accepted_in_every_field():
    body = "Classification: fix\n" + "".join(f"{f}: unknown\n" for f in cdr.REQUIRED)
    assert cdr.problems(body) == []


@pytest.mark.parametrize("line", [
    "Detected-by: agent:" + AGENT,
    "Detected-by: check:watcher",
    "Detected-by: external:a user report",
    "Detection-trigger: automated",
    "Detected-at: 2026-11-04T07:43:04Z",
    "Detected-at: 2028-02-29 07:43+0100",
    "Detection-record: 2026-11-17T07:43:04.620488+00:00",
])
def test_accepted_values(line):
    name = line.split(":", 1)[0]
    body = "Classification: fix\n" + "".join(l for l in BLOCK.splitlines(True) if not l.startswith(name + ":"))
    assert cdr.problems(body + line + "\n") == []


@pytest.mark.parametrize("line", [
    "Detected-by: me",
    "Detected-by: agent:not-a-uuid",
    "Detection-trigger: someone asked",
    "Detected-at: last week",
    "Detected-at: 2026-02-30",
    "Detected-at: 2026-11-04T24:00Z",
    "Detection-record: two words",
    "Defect-in: `abc123`",
    "Detected-by: external:Reporter <reporter@example.org>",
])
def test_rejected_values(line):
    name = line.split(":", 1)[0]
    body = "Classification: fix\n" + "".join(l for l in BLOCK.splitlines(True) if not l.startswith(name + ":"))
    found = cdr.problems(body + line + "\n")
    assert len(found) == 1 and name in found[0]


def test_a_block_in_a_code_fence_or_quote_does_not_count():
    fenced = "Classification: fix\n```\n" + BLOCK + "```\n"
    quoted = "Classification: fix\n" + "".join("> " + l for l in BLOCK.splitlines(True))
    assert len(cdr.problems(fenced)) == len(cdr.REQUIRED)
    assert len(cdr.problems(quoted)) == len(cdr.REQUIRED)


def test_prompted_by_needs_a_prompted_trigger():
    body = "Classification: fix\n" + BLOCK + "Prompted-by: operator\n"
    assert cdr.problems(body) == ["`Prompted-by:` is given but `Detection-trigger:` is not `prompted`"]
    assert cdr.problems(body.replace("unprompted", "prompted")) == []


def test_a_prompted_detection_names_who_prompted_it():
    body = "Classification: fix\n" + BLOCK.replace("unprompted", "prompted")
    found = cdr.problems(body)
    assert len(found) == 1 and "Prompted-by" in found[0]
    assert cdr.problems(body + "Prompted-by: unknown\n") == []


def test_the_last_line_of_a_field_wins():
    body = "Classification: fix\nDetected-by: me\n" + BLOCK
    assert cdr.problems(body) == []


def test_the_cli_exits_nonzero_with_annotations(tmp_path):
    bad = subprocess.run([sys.executable, str(SCRIPT)], input="Classification: fix\n",
                         text=True, capture_output=True)
    assert bad.returncode == 1 and "::error::" in bad.stdout
    body = tmp_path / "body.md"
    body.write_text("Classification: fix\n" + BLOCK)
    ok = subprocess.run([sys.executable, str(SCRIPT), "--body-file", str(body)],
                        text=True, capture_output=True)
    assert ok.returncode == 0 and "ok" in ok.stdout


# --- finding lines (any PR) --------------------------------------------------

FINDING = "2026-11-28T14:29:38.517716+00:00"


def test_finding_lines_are_read_in_order_outside_code_and_quotes():
    body = (f"Resolves-finding: {FINDING}\n"
            "Addresses-finding: 2026-04-25T10:06:56.263488\n"
            "```\nResolves-finding: 2026-01-01T00:00:00+00:00\n```\n"
            "> Addresses-finding: 2026-01-02T00:00:00+00:00\n")
    assert cdr.finding_lines(body) == [
        ("resolves", FINDING), ("addresses", "2026-04-25T10:06:56.263488")]


def test_well_formed_finding_lines_pass_on_any_classification():
    for classification in ("Classification: capability\n", "Classification: fix\n" + BLOCK, ""):
        body = classification + f"Resolves-finding: {FINDING}\n" + SIG
        assert cdr.problems(body) == [], classification


@pytest.mark.parametrize("value", [
    "#3419", "none", "2026-11-28", "2026-11-28T14:29:38 extra", "",
    # The right shape, but no stored row can carry these times.
    "2026-02-30T14:29:38.517716+00:00", "2026-02-29T00:00:00+00:00", "2026-13-01T00:00:00",
    "2026-11-28T25:00:00+00:00", "2026-11-28T14:60:00", "2026-11-28T14:29:38+24:00",
])
def test_a_finding_line_must_hold_a_discovery_id(value):
    found = cdr.problems(f"Classification: capability\nResolves-finding: {value}\n")
    assert len(found) == 1 and "not a discovery id" in found[0]


@pytest.mark.parametrize("value", ["2028-02-29T12:00:00.5+00:00", "2026-12-31T23:59:59Z", "2026-04-25T10:06:56"])
def test_a_real_instant_passes_as_a_discovery_id(value):
    assert cdr.problems(f"Resolves-finding: {value}\n") == []


def test_one_finding_cannot_be_both_resolved_and_addressed():
    body = f"Resolves-finding: {FINDING}\nAddresses-finding: {FINDING}\n"
    (problem,) = cdr.problems(body)
    assert "both" in problem


def test_a_repeated_line_of_one_kind_is_not_a_conflict():
    assert cdr.problems(f"Addresses-finding: {FINDING}\naddresses-finding: {FINDING}\n") == []


def test_the_cli_reports_a_bad_finding_line_on_a_non_fix_pr():
    bad = subprocess.run([sys.executable, str(SCRIPT)], input="Resolves-finding: #1\n",
                         text=True, capture_output=True)
    assert bad.returncode == 1 and "Finding lines" in bad.stdout
