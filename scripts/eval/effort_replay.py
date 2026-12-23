#!/usr/bin/env python3
"""Replay recorded incidents of effort that ran without a result.

Each case in the fixture carries two views of the same stretch of work:

* ``recorded``: what the server held about it (check-ins, outcome rows by
  provenance, tool-outcome rollups).  For the incidents this is measured.
* ``starter_tally``: counts that whatever started the work could have kept
  (started, finished, failed, still running).  No producer sends these today,
  so every tally in the fixture is constructed.

The evaluator asks one question of each view: does it give the incidents a
reading that no control case shares?  It reports the answer and, for the
recorded view, how common the incidents' reading is in ordinary work.

This is mechanism validation.  It scores no agent, and it does not estimate
how well a tally would detect incidents in live use.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any, Mapping

SCHEMA = "unitares.effort-replay.v0"
RESULT_SCHEMA = "unitares.effort-replay.result.v0"
REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_FIXTURE = REPO_ROOT / "tests/effort_replay/incidents-v0.json"
DEFAULT_REPORT = REPO_ROOT / "docs/evaluations/effort-replay/result-v0.md"

KINDS = ("incident", "control")
BASES = ("measured", "constructed")
RECORDED_BASES = (*BASES, "not_identified")
RECORDED_INTS = (
    "sessions",
    "checkins",
    "max_checkins_one_session_hour",
    "outside_results",
    "tool_outcome_rollups",
)
TALLY_INTS = ("started", "finished_ok", "failed", "running", "declared_parallel")
RULE_INTS = ("min_checkins_busy", "min_same_failures", "running_over_declared_factor")

# Readings of the recorded view.
SESSION_NOT_IDENTIFIED = "session_not_identified"
NOTHING_RECORDED = "nothing_recorded"
NOT_BUSY = "not_busy"
OUTSIDE_RESULT_SEEN = "outside_result_seen"
BUSY_NO_OUTSIDE_RESULT = "busy_no_outside_result"

# Readings of the starter tally.
NO_TALLY = "no_tally"
UNREMARKABLE = "unremarkable"
SAME_FAILURE_NO_SUCCESS = "same_failure_no_success"
RUNNING_OVER_DECLARED = "running_over_declared"


class ReplayError(ValueError):
    """Raised when the fixture violates its declared contract."""


def _require_count(owner: str, mapping: Mapping[str, Any], key: str) -> int:
    value = mapping.get(key)
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ReplayError(f"{owner}: {key!r} must be a non-negative integer")
    return value


def validate_fixture(fixture: Mapping[str, Any]) -> None:
    """Check the fixture's shape and its internal arithmetic."""
    if fixture.get("schema") != SCHEMA:
        raise ReplayError(f"schema must be {SCHEMA!r}")

    rules = fixture.get("rules")
    if not isinstance(rules, Mapping):
        raise ReplayError("rules must be an object")
    for key in RULE_INTS:
        if _require_count("rules", rules, key) < 1:
            raise ReplayError(f"rules: {key!r} must be at least 1")

    base = fixture.get("base_rate")
    if not isinstance(base, Mapping) or base.get("basis") not in BASES:
        raise ReplayError("base_rate must be an object with a known basis")
    busy = _require_count("base_rate", base, "busy_agent_hours")
    without = _require_count("base_rate", base, "busy_without_outside_result")
    if busy < 1 or without > busy:
        raise ReplayError("base_rate: counts are inconsistent")

    cases = fixture.get("cases")
    if not isinstance(cases, list) or not cases:
        raise ReplayError("cases must be a non-empty list")
    seen: set[str] = set()
    for case in cases:
        case_id = case.get("id")
        if not isinstance(case_id, str) or not case_id or case_id in seen:
            raise ReplayError(f"case id missing or repeated: {case_id!r}")
        seen.add(case_id)
        if case.get("kind") not in KINDS:
            raise ReplayError(f"{case_id}: kind must be one of {KINDS}")

        recorded = case.get("recorded")
        if not isinstance(recorded, Mapping) or recorded.get("basis") not in RECORDED_BASES:
            raise ReplayError(f"{case_id}: recorded needs a known basis")
        for key in RECORDED_INTS:
            _require_count(f"{case_id}.recorded", recorded, key)
        if recorded["max_checkins_one_session_hour"] > recorded["checkins"]:
            raise ReplayError(f"{case_id}: one session-hour exceeds all check-ins")

        tally = case.get("starter_tally")
        if tally is None:
            continue
        if not isinstance(tally, Mapping) or tally.get("basis") not in BASES:
            raise ReplayError(f"{case_id}: starter_tally needs a known basis")
        for key in TALLY_INTS:
            _require_count(f"{case_id}.starter_tally", tally, key)
        if not isinstance(tally.get("same_error"), bool):
            raise ReplayError(f"{case_id}: same_error must be true or false")
        settled = tally["finished_ok"] + tally["failed"] + tally["running"]
        if settled > tally["started"]:
            raise ReplayError(f"{case_id}: more runs settled than started")

    kinds = {case["kind"] for case in cases}
    if kinds != set(KINDS):
        raise ReplayError("the fixture needs at least one incident and one control")


def load_fixture(path: Path = DEFAULT_FIXTURE) -> dict[str, Any]:
    try:
        fixture = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ReplayError(f"cannot load fixture {path}: {exc}") from exc
    validate_fixture(fixture)
    return fixture


def read_recorded(recorded: Mapping[str, Any], rules: Mapping[str, Any]) -> str:
    """Name what the server's own rows say about a stretch of work."""
    if recorded["basis"] == "not_identified":
        return SESSION_NOT_IDENTIFIED
    if recorded["outside_results"] > 0:
        return OUTSIDE_RESULT_SEEN
    if (
        recorded["checkins"] == 0
        and recorded["tool_outcome_rollups"] == 0
        and not recorded.get("self_reported_result_seen")
    ):
        return NOTHING_RECORDED
    if recorded["max_checkins_one_session_hour"] >= rules["min_checkins_busy"]:
        return BUSY_NO_OUTSIDE_RESULT
    return NOT_BUSY


def read_tally(tally: Mapping[str, Any] | None, rules: Mapping[str, Any]) -> str:
    """Name what the starter's counts say.  A tripwire, not a verdict."""
    if tally is None:
        return NO_TALLY
    if tally["running"] > tally["declared_parallel"] * rules["running_over_declared_factor"]:
        return RUNNING_OVER_DECLARED
    if (
        tally["finished_ok"] == 0
        and tally["same_error"]
        and tally["failed"] >= rules["min_same_failures"]
    ):
        return SAME_FAILURE_NO_SUCCESS
    return UNREMARKABLE


def _view(cases: list[dict[str, Any]], key: str) -> dict[str, Any]:
    incident = {c["id"]: c[key] for c in cases if c["kind"] == "incident"}
    control = {c["id"]: c[key] for c in cases if c["kind"] == "control"}
    shared = sorted(set(incident.values()) & set(control.values()))
    return {
        "incident_readings": incident,
        "control_readings": control,
        "shared_readings": shared,
        "separates": not shared,
    }


def evaluate(fixture: Mapping[str, Any]) -> dict[str, Any]:
    validate_fixture(fixture)
    rules = fixture["rules"]
    cases = [
        {
            "id": case["id"],
            "kind": case["kind"],
            "recorded_basis": case["recorded"]["basis"],
            "tally_basis": (case.get("starter_tally") or {}).get("basis"),
            "recorded": read_recorded(case["recorded"], rules),
            "tally": read_tally(case.get("starter_tally"), rules),
        }
        for case in fixture["cases"]
    ]
    base = fixture["base_rate"]
    incidents = [c for c in cases if c["kind"] == "incident"]
    return {
        "schema": RESULT_SCHEMA,
        "classification": dict(fixture.get("classification", {})),
        "rules": dict(rules),
        "cases": cases,
        "recorded_view": _view(cases, "recorded"),
        "tally_view": _view(cases, "tally"),
        "incidents_with_nothing_recorded": sorted(
            c["id"] for c in incidents if c["recorded"] == NOTHING_RECORDED
        ),
        "incidents_with_session_not_identified": sorted(
            c["id"] for c in incidents if c["recorded"] == SESSION_NOT_IDENTIFIED
        ),
        "base_rate": {
            "basis": base["basis"],
            "window_start_utc": base.get("window_start_utc"),
            "window_end_utc": base.get("window_end_utc"),
            "busy_agent_hours": base["busy_agent_hours"],
            "busy_without_outside_result": base["busy_without_outside_result"],
            "agents": base.get("agents"),
            "share_without_outside_result": round(
                base["busy_without_outside_result"] / base["busy_agent_hours"], 3
            ),
        },
    }


def render_report(result: Mapping[str, Any]) -> str:
    base = result["base_rate"]
    recorded = result["recorded_view"]
    tally = result["tally_view"]
    rules = result["rules"]
    yes_no = {True: "yes", False: "no"}
    lines = [
        "# Effort replay: v0 result",
        "",
        "**Evidence class:** mechanism validation only.",
        "**Recorded view:** measured for two incidents, not identifiable for the third; constructed for the controls.",
        "**Starter tallies:** constructed for every case. No producer sends them today.",
        "**Detection performance:** not evaluated.",
        "",
        "Generated by `python3 scripts/eval/effort_replay.py --write` from",
        "`tests/effort_replay/incidents-v0.json`. Do not edit by hand.",
        "",
        "## What was replayed",
        "",
        "Three incidents from the operator's deployment in December 2026 in which work",
        "kept running and produced nothing, and four ordinary cases for contrast.",
        "",
        "| Case | Kind | Recorded view reads | Starter tally reads |",
        "|---|---|---|---|",
    ]
    for case in result["cases"]:
        lines.append(
            f"| `{case['id']}` | {case['kind']} | {case['recorded']} | {case['tally']} |"
        )
    lines += [
        "",
        "## Result",
        "",
        f"- **Recorded view separates incidents from controls: {yes_no[recorded['separates']]}.**"
        + (
            f" Shared readings: {', '.join(recorded['shared_readings'])}."
            if recorded["shared_readings"]
            else ""
        ),
        f"- **Starter tally separates incidents from controls: {yes_no[tally['separates']]}.**"
        " This holds by construction of the tallies and shows only that the three"
        " incidents share a shape a starter could count.",
        f"- Incidents the server held no row about: {len(result['incidents_with_nothing_recorded'])}"
        f" of {len(recorded['incident_readings'])}"
        + (
            " (" + ", ".join(f"`{i}`" for i in result["incidents_with_nothing_recorded"]) + ")."
            if result["incidents_with_nothing_recorded"]
            else "."
        ),
        f"- Incidents whose launching session could not be picked out of the records:"
        f" {len(result['incidents_with_session_not_identified'])}"
        + (
            " (" + ", ".join(f"`{i}`" for i in result["incidents_with_session_not_identified"]) + ")."
            if result["incidents_with_session_not_identified"]
            else "."
        ),
        "",
        "## Base rate of the recorded reading",
        "",
        f"Between {base['window_start_utc']} and {base['window_end_utc']},"
        f" {base['busy_agent_hours']} agent-hours across {base['agents']} agents had at least"
        f" {rules['min_checkins_busy']} check-ins. {base['busy_without_outside_result']} of them"
        f" ({base['share_without_outside_result']:.1%}) had no outcome row from outside the agent."
        " A rule that fires on `busy_no_outside_result` would therefore fire on almost"
        " every busy hour. Query: `docs/evaluations/effort-replay/base-rate.sql`.",
        "",
        "## Tripwire rules used on the tally",
        "",
        f"- `same_failure_no_success`: no run finished, and at least {rules['min_same_failures']}"
        " failed with the same error.",
        f"- `running_over_declared`: more than {rules['running_over_declared_factor']} times the"
        " declared parallelism is still running.",
        "",
        "These are noise floors for a readout. They carry no enforcement and grade no agent.",
        "",
        "## Limits",
        "",
        "- Three incidents from one deployment. The controls are constructed, not sampled.",
        "- The tallies were written after the fact from incident notes and logs. For the",
        "  sign-in sweep the number of trials that started was never recorded.",
        "- A tally only exists if the code that starts work counts and sends it. Whether",
        "  launchers will do that is not tested here.",
        "- A busy hour without an outside result is not a fault. Most ordinary work has none.",
        "",
        "## Next step this fixture is meant to gate",
        "",
        "An ingest path for starter tallies, replayed through the real route with these",
        "cases as its acceptance test. Until then the tally column describes a signal",
        "that does not exist.",
        "",
    ]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--fixture", type=Path, default=DEFAULT_FIXTURE)
    parser.add_argument("--json", action="store_true", help="print the result as JSON")
    parser.add_argument("--write", action="store_true", help=f"write {DEFAULT_REPORT.name}")
    args = parser.parse_args(argv)

    result = evaluate(load_fixture(args.fixture))
    if args.write:
        DEFAULT_REPORT.write_text(render_report(result), encoding="utf-8")
    print(json.dumps(result, indent=2) if args.json else render_report(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
