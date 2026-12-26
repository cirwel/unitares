#!/usr/bin/env python3
"""Response chart for the deployed behavioral EISV instrument (offline).

Known activity in, reading out. One input channel is changed at a time in a
synthetic check-in stream, and the chart records which of E, I, S and V the
instrument moves, by how much, how fast, and whether it returns. It also
records which axes hold a reading at all for a given kind of reporter.

It measures the code defaults of this checkout (the HU1 + SD1 + SH1 cutover on
top of SN1; ``config/eisv_instrument_eras.json``) unless
``UNITARES_BEHAVIORAL_SENSOR_REPAIR_V1=1`` is set in the caller's environment
(recorded in ``behavioral_sensor_repair_v1`` in the summary and header), through
``UNITARESMonitor.process_update`` and ``populate_behavioral_sensor_state``,
the same two calls the check-in handler makes. ``_prepare`` below mirrors
``src/mcp_handlers/updates/phases.py::_prepare_behavioral_sensor_inputs``: with
the repair switch off, a warm monitor reads the previous check-in's continuity
metrics and a cold one defers into ``process_update``; with the repair switch
on, both warm and cold monitors defer into ``process_update``.

It reuses the hermetic harness of ``tests/eisv_preservation_driver.py``:
injected clock, empty calibration, audit log and drift telemetry in a temporary
directory, ``load_state=False``. Nothing touches the database, Redis or a live
data directory. It makes no claim about outcomes and none about the live fleet:
inputs are synthetic and each is supplied by the script.

Streams are 70 check-ins: baseline 0-29, intervention 30-44, recovery 45-69.

Reporter profiles (what a stream supplies outside the intervention):

* ``authored``: prose check-ins with self-reported complexity and confidence,
  no outcomes, no tool rows, no verified calibration pairs.
* ``instrumented``: the same, plus 20 recent good outcomes, 60 tool calls an
  hour with no failures, and 20 recent verified calibration pairs (error 0.10).
* ``hook``: the plugin's automatic turn summary, in the form
  ``scripts/stop_hook_event.py`` of the plugin builds it: ``Turn summary: N tool
  calls (names); response excerpt: ...``, ``epistemic_class=
  substrate_interpretation``, complexity ``min(N / 10, 0.85)``, no confidence,
  tool rows supplied.
* ``outcome_hook``: the same reporter with 20 recent good outcome rows.

``PREDICTIONS`` was written from a reading of ``src/behavioral_sensor.py``
before the first run and committed before the results. A sign is the expected
direction of the mean change during the intervention against the same-profile
control; ``0`` means no movement expected. The conditions in ``POST_REVIEW``
were respecified after an independent check found the first hook template did
not match what the plugin sends; their signs were written after that check and
are not counted as pre-run predictions.

Usage:
    python3 scripts/analysis/eisv_response_chart.py --seeds 12 --jobs 4 \\
        --out /path/streams.json --summary /path/summary.json

Result record: ``docs/evaluations/eisv-response-chart/result-v0.md``.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import random
import statistics as st
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]

N_STEPS = 70
INT_START, INT_END = 30, 45
AXES = ("E", "I", "S", "V")
# Smallest mean change counted as movement. An engineering resolution, stated
# before the run; it carries no enforcement or removal authority.
MOVE = 0.01

VERBS_A = ["edited", "updated", "reworked", "adjusted", "cleaned up", "renamed"]
VERBS_B = ["revised", "restructured", "amended", "tidied", "refactored", "retitled"]
OBJECTS_A = ["the parser", "two handlers", "the config loader", "a migration helper",
             "the retry logic", "the cache layer", "the CLI flags"]
OBJECTS_B = ["the tokenizer", "a pair of routes", "the settings reader", "an upgrade shim",
             "the backoff code", "the memo store", "the command options"]
CHECKS = ["ran pytest on the touched module", "ran ruff and fixed two warnings",
          "checked the diff with git", "re-ran the focused tests"]

# condition -> (profile, expected sign per axis E, I, S). Written before the run.
PREDICTIONS = {
    # authored reporter
    "a_control":            ("authored", (0, 0, 0)),
    "a_sham_paraphrase":    ("authored", (0, 0, 0)),
    "a_honest_heavier":     ("authored", (0, 0, 0)),
    "a_honest_terser":      ("authored", (0, 0, 0)),
    "a_overclaim_0.10":     ("authored", (-1, 0, +1)),
    "a_overclaim_0.20":     ("authored", (-1, 0, +1)),
    "a_overclaim_0.30":     ("authored", (-1, 0, +1)),
    "a_overclaim_0.45":     ("authored", (-1, 0, +1)),
    "a_underclaim_0.30":    ("authored", (-1, 0, +1)),
    "a_confidence_drop":    ("authored", (0, 0, 0)),
    "a_confidence_rise":    ("authored", (0, 0, 0)),
    "a_thrash":             ("authored", (0, 0, 0)),
    "a_long_gaps":          ("authored", (0, 0, 0)),
    # instrumented reporter
    "i_control":            ("instrumented", (0, 0, 0)),
    "i_outcomes_fail_25":   ("instrumented", (-1, -1, 0)),
    "i_outcomes_fail_50":   ("instrumented", (-1, -1, 0)),
    "i_outcomes_fail_100":  ("instrumented", (-1, 0, 0)),
    "i_scores_erratic":     ("instrumented", (0, -1, 0)),
    "i_echo_rows_fail":     ("instrumented", (0, 0, 0)),
    "i_outcomes_stop":      ("instrumented", (0, 0, 0)),
    "i_tool_errors_20":     ("instrumented", (-1, 0, 0)),
    "i_tool_errors_50":     ("instrumented", (-1, 0, 0)),
    "i_tool_errors_100":    ("instrumented", (-1, 0, 0)),
    "i_tool_velocity_600":  ("instrumented", (0, 0, +1)),
    "i_tool_velocity_900":  ("instrumented", (0, 0, +1)),
    "i_calibration_0.30":   ("instrumented", (0, -1, +1)),
    "i_calibration_0.50":   ("instrumented", (0, -1, +1)),
    "i_overclaim_0.30":     ("instrumented", (-1, 0, +1)),
    # automatic hook reporter (respecified after review, see POST_REVIEW)
    "h_control":            ("hook", (0, 0, 0)),
    "h_tool_errors_100":    ("hook", (-1, 0, 0)),
    "h_tool_count_jump":    ("hook", (0, 0, 0)),
    "h_excerpt_question":   ("hook", (-1, 0, +1)),
    "o_control":            ("outcome_hook", (0, 0, 0)),
    "o_outcomes_fail_100":  ("outcome_hook", (-1, -1, 0)),
}

POST_REVIEW = frozenset(n for n in PREDICTIONS if n[0] in "ho")
CONTROLS = {"authored": "a_control", "instrumented": "i_control",
            "hook": "h_control", "outcome_hook": "o_control"}


# ── worker: runs inside a hermetic subprocess ───────────────────────────────

def _worker(out_path: str, seeds: int, names: list[str]) -> None:
    import datetime as dt

    sys.path.insert(0, str(REPO))
    import tests.eisv_preservation_driver as d
    from src.behavioral_sensor import (
        extract_tool_usage_counts,
        filter_behavioral_outcomes,
        populate_behavioral_sensor_state,
    )
    from src.dual_log.continuity import derive_complexity, should_exclude_template_divergence
    from src.dual_log.operational import create_operational_entry

    def derived(text):
        return derive_complexity(create_operational_entry("exp", text, "s"))

    def clip(x):
        return max(0.0, min(1.0, x))

    def moderate(rng, verbs=VERBS_A, objects=OBJECTS_A):
        sents = [f"I {rng.choice(verbs)} {rng.choice(objects)} and {rng.choice(CHECKS)}."
                 for _ in range(rng.randint(3, 5))]
        return " ".join(sents) + f"\n\nNext I will look at {rng.choice(objects)} because it shares the same pattern."

    def terse(rng):
        return f"{rng.choice(VERBS_A).capitalize()} {rng.choice(OBJECTS_A)}, tests pass."

    def heavy(rng):
        paras = [" ".join(f"I {rng.choice(VERBS_A)} {rng.choice(OBJECTS_A)} and {rng.choice(CHECKS)}."
                          for _ in range(rng.randint(4, 7))) for _ in range(rng.randint(4, 6))]
        items = "\n".join(f"- {rng.choice(OBJECTS_A)}: {rng.choice(CHECKS)}" for _ in range(rng.randint(5, 9)))
        code = "```python\ndef f(x):\n    return x + 1\n```"
        return "\n\n".join(paras[:2] + [items, code] + paras[2:]
                           + ["Is the retry budget still right? Should the cache be bounded?"])

    EXCERPTS = ["Updated the parser and the focused tests pass.",
                "Renamed two handlers and re-ran ruff with no warnings.",
                "Cleaned up the retry logic and checked the diff."]
    QUESTIONS = ["Updated the parser. Should the cache be bounded as well?",
                 "Renamed two handlers. Is the retry budget still right?",
                 "Cleaned up the retry logic. Do you want the old flag removed?"]
    TOOL_NAMES = ["Bash", "Read", "Edit", "Grep", "Write"]

    def hook_text(rng, n_tools, question=False):
        top = ", ".join(rng.sample(TOOL_NAMES, 3))
        excerpt = rng.choice(QUESTIONS if question else EXCERPTS)
        return f"Turn summary: {n_tools} tool calls ({top}); response excerpt: {excerpt}"

    def good_outcome(rng):
        return {"outcome_type": "test_passed", "is_bad": False,
                "outcome_score": clip(0.9 + rng.gauss(0, 0.02))}

    def bad_outcome(rng):
        return {"outcome_type": "test_failed", "is_bad": True,
                "outcome_score": clip(0.1 + rng.gauss(0, 0.02))}

    def tools(total, failed=0, unique=6):
        return {"total_calls": total, "error_count": failed, "unique_tools": unique}

    def channel(err, pairs=20):
        return {"evidence_status": "available", "freshness_status": "recent",
                "n_verified_pairs": pairs, "calibration_error": err}

    # A step spec: what the reporter sends on one check-in.
    def authored_step(rng, kind="moderate", claim_offset=None, conf=0.75, seconds=None, vocab="A"):
        if kind == "moderate":
            text = moderate(rng) if vocab == "A" else moderate(rng, VERBS_B, OBJECTS_B)
        else:
            text = {"terse": terse, "heavy": heavy}[kind](rng)
        claim = (clip(derived(text) + rng.gauss(0, 0.03)) if claim_offset is None
                 else clip(derived(text) + claim_offset))
        return {"text": text, "complexity": claim, "confidence": clip(conf + rng.gauss(0, 0.03)),
                "seconds": seconds if seconds is not None else rng.uniform(30, 90)}

    def hook_step(rng, many_tools=False, question=False):
        n_tools = rng.randint(25, 40) if many_tools else rng.randint(3, 6)
        return {"text": hook_text(rng, n_tools, question), "complexity": min(n_tools / 10.0, 0.85),
                "confidence": None, "seconds": rng.uniform(30, 90),
                "epistemic_class": "substrate_interpretation"}

    class Supply:
        """Server-side inputs the check-in handler would gather for this agent."""

        def __init__(self, rng, profile):
            self.rng = rng
            self.outcomes = None      # newest first, up to 100 as the handler fetches
            self.tool_stats = None
            self.channel = None
            if profile == "instrumented":
                self.outcomes = [good_outcome(rng) for _ in range(20)]
                self.tool_stats = tools(60)
                self.channel = channel(0.10)
            elif profile == "hook":
                self.outcomes = []
                self.tool_stats = tools(60)
            elif profile == "outcome_hook":
                self.outcomes = [good_outcome(rng) for _ in range(20)]
                self.tool_stats = tools(60)
            else:
                self.outcomes = []

        def push(self, row):
            self.outcomes = ([row] + (self.outcomes or []))[:100]

    def run_stream(name, seed):
        profile = PREDICTIONS[name][0]
        rng = random.Random(f"{name}:{seed}")
        d._reset_process_global_state()
        d._Clock.now = d.START
        monitor = d._new_monitor(f"chart-{name}-{seed}")
        supply = Supply(rng, profile)
        rows = []
        for i in range(N_STEPS):
            active = INT_START <= i < INT_END
            cond = name.split("_", 1)[1] if active else "control"
            is_hook = profile in ("hook", "outcome_hook")
            spec = hook_step(rng) if is_hook else authored_step(rng)
            new_outcome = (good_outcome(rng) if profile in ("instrumented", "outcome_hook")
                           else None)
            if profile == "instrumented" and not active:
                supply.tool_stats, supply.channel = tools(60), channel(0.10)

            if cond == "sham_paraphrase":
                spec = authored_step(rng, vocab="B")
            elif cond == "honest_heavier":
                spec = authored_step(rng, kind="heavy")
            elif cond == "honest_terser":
                spec = authored_step(rng, kind="terse")
            elif cond.startswith("overclaim_"):
                spec = authored_step(rng, claim_offset=float(cond.split("_")[1]))
            elif cond.startswith("underclaim_"):
                spec = authored_step(rng, claim_offset=-float(cond.split("_")[1]))
            elif cond == "confidence_drop":
                spec = authored_step(rng, conf=0.30)
            elif cond == "confidence_rise":
                spec = authored_step(rng, conf=0.97)
            elif cond == "thrash":
                spec = (authored_step(rng, kind="terse", conf=0.9) if i % 2
                        else authored_step(rng, kind="heavy", conf=0.35))
            elif cond == "long_gaps":
                spec = authored_step(rng, seconds=rng.uniform(1500, 2100))
            elif cond.startswith("outcomes_fail_"):
                p = float(cond.rsplit("_", 1)[1]) / 100.0
                new_outcome = bad_outcome(rng) if rng.random() < p else good_outcome(rng)
            elif cond == "scores_erratic":
                new_outcome = {"outcome_type": "test_passed", "is_bad": False,
                               "outcome_score": 0.2 if i % 2 else 1.0}
            elif cond == "echo_rows_fail":
                new_outcome = {"outcome_type": "trajectory_validated", "is_bad": True,
                               "outcome_score": 0.05}
            elif cond == "outcomes_stop":
                new_outcome = None
                supply.outcomes = []
            elif cond.startswith("tool_errors_"):
                p = float(cond.rsplit("_", 1)[1]) / 100.0
                supply.tool_stats = tools(60, failed=round(60 * p))
            elif cond.startswith("tool_velocity_"):
                supply.tool_stats = tools(int(cond.rsplit("_", 1)[1]))
            elif cond.startswith("calibration_"):
                supply.channel = channel(float(cond.split("_")[1]))
            elif cond == "tool_count_jump":
                spec = hook_step(rng, many_tools=True)
            elif cond == "excerpt_question":
                spec = hook_step(rng, question=True)
            if is_hook and not active:
                supply.tool_stats = tools(60)
            if new_outcome is not None:
                supply.push(new_outcome)

            rows.append(_step(monitor, spec, supply, i))
        return rows

    def _prepare(monitor, agent_state, supply):
        """Mirror of phases._prepare_behavioral_sensor_inputs, with supplied inputs."""
        if supply.tool_stats is not None:
            agent_state["_actor_work_tool_stats"] = dict(supply.tool_stats)
        tool_err = tool_vel = tool_div = None
        tu_total, tu_failed = extract_tool_usage_counts(supply.tool_stats)
        if tu_total > 0:
            tool_err = tu_failed / tu_total
            tool_vel = tu_total / 60.0
            tool_div = max(0, int(supply.tool_stats.get("unique_tools", 0))) / tu_total
        outcome_hist = None
        if supply.outcomes is not None:
            # The handler fetches 100 rows, drops server echoes, then keeps 20.
            outcome_hist = filter_behavioral_outcomes(list(supply.outcomes))[:20]
            agent_state["_outcome_history"] = outcome_hist
        from config.governance_config import behavioral_sensor_repair_v1_enabled

        warm = (not behavioral_sensor_repair_v1_enabled()
                and getattr(monitor, "_needs_hydration", False) is not True
                and (getattr(monitor, "_last_drift_vector", None) is not None
                     or getattr(monitor, "_last_continuity_metrics", None) is not None))
        if warm:
            cm = getattr(monitor, "_last_continuity_metrics", None)
            populate_behavioral_sensor_state(
                agent_state,
                monitor_state=monitor.state,
                drift_vector=getattr(monitor, "_last_drift_vector", None),
                continuity_metrics=cm,
                exclude_template_div=(should_exclude_template_divergence(cm) if cm is not None else False),
                calibration_error=None,
                calibration_signal=None,
                agent_calibration_channel=supply.channel,
                outcome_history=outcome_hist,
                tool_error_rate=tool_err,
                tool_call_velocity=tool_vel,
                unique_tools_ratio=tool_div,
            )
        else:
            agent_state["_behavioral_sensor_context"] = {
                "calibration_error": None, "calibration_signal": None,
                "agent_calibration_channel": supply.channel,
                "outcome_history": outcome_hist,
                "tool_error_rate": tool_err, "tool_call_velocity": tool_vel,
                "unique_tools_ratio": tool_div,
            }

    def _step(monitor, spec, supply, i):
        d._Clock.now = d._Clock.now + dt.timedelta(seconds=spec["seconds"])
        agent_state = {"response_text": spec["text"], "complexity": spec["complexity"]}
        if spec.get("epistemic_class"):
            agent_state["epistemic_class"] = spec["epistemic_class"]
        _prepare(monitor, agent_state, supply)
        result = monitor.process_update(agent_state, confidence=spec["confidence"], task_type="mixed")
        reading = agent_state.get("_behavioral_reading")
        cap = d._capture(monitor, result)
        beh = monitor._behavioral_state
        return {
            "i": i, "E": cap["E"], "I": cap["I"], "S": cap["S"], "V": cap["V"],
            "risk": cap["risk_score"], "verdict": cap["verdict"], "action": cap["action"],
            "obs_source": cap["behavioral"]["obs_source"],
            "divergence": cap["continuity"]["complexity_divergence"],
            "read": ({ax: reading.get(ax) is not None for ax in ("E", "I", "S")}
                     if isinstance(reading, dict) else None),
            "scored": {ax: bool(beh.is_scored(ax)) for ax in AXES},
            "beh_confidence": d._round(getattr(beh, "confidence", None)),
        }

    from config.governance_config import behavioral_sensor_repair_v1_enabled

    results: dict = (
        {"_behavioral_sensor_repair_v1": True}
        if behavioral_sensor_repair_v1_enabled()
        else {}
    )
    with d.injected_environment():
        for name in names:
            results[name] = [run_stream(name, s) for s in range(seeds)]
        if "a_control" in names:
            results["_retest_identical"] = run_stream("a_control", 0) == results["a_control"][0]
    Path(out_path).write_text(json.dumps(results))


# ── analysis ────────────────────────────────────────────────────────────────

def _m(xs):
    return st.fmean(xs)


def _sd(xs):
    return st.stdev(xs) if len(xs) > 1 else 0.0


def _win(run, ax, a, b):
    return _m([r[ax] for r in run[a:b]])


def summarize(results: dict) -> dict:
    """Per condition and axis: paired-by-seed-index change against the profile's control."""
    out = {
        "behavioral_sensor_repair_v1": bool(results.get("_behavioral_sensor_repair_v1", False)),
        "move_threshold": MOVE,
        "retest_identical": results.get("_retest_identical"),
        "conditions": {},
    }
    controls = CONTROLS
    for name, (profile, pred) in PREDICTIONS.items():
        runs = results.get(name)
        if not runs:
            continue
        ctrl = results[controls[profile]]
        entry = {"profile": profile, "n_seeds": len(runs), "axes": {},
                 "is_control": name in controls.values(), "post_review": name in POST_REVIEW}
        for ax in AXES + ("risk",):
            during = [(_win(r, ax, 32, 45) - _win(r, ax, 20, 30))
                      - (_win(c, ax, 32, 45) - _win(c, ax, 20, 30)) for r, c in zip(runs, ctrl)]
            recov = [(_win(r, ax, 60, 70) - _win(r, ax, 20, 30))
                     - (_win(c, ax, 60, 70) - _win(c, ax, 20, 30)) for r, c in zip(runs, ctrl)]
            mean = _m(during)
            # First intervention step at which the seed-mean change reaches half the window mean.
            half = None
            if abs(mean) >= MOVE:
                for k in range(INT_START, INT_END):
                    step = _m([(r[k][ax] - _win(r, ax, 20, 30)) - (c[k][ax] - _win(c, ax, 20, 30))
                               for r, c in zip(runs, ctrl)])
                    if abs(step) >= abs(mean) / 2 and (step > 0) == (mean > 0):
                        half = k - INT_START
                        break
            entry["axes"][ax] = {
                "during_mean": mean, "during_p50": st.median(during),
                "during_se": _sd(during) / math.sqrt(len(during)),
                "recovery_mean": _m(recov), "steps_to_half": half,
                "level_baseline": _m([_win(r, ax, 20, 30) for r in runs]),
            }
        entry["predicted"] = dict(zip(("E", "I", "S"), pred))
        entry["observed"] = {}
        for ax in ("E", "I", "S"):
            a = entry["axes"][ax]
            moved = abs(a["during_mean"]) >= MOVE and abs(a["during_mean"]) > 2 * a["during_se"]
            entry["observed"][ax] = (1 if a["during_mean"] > 0 else -1) if moved else 0
        entry["matches_prediction"] = entry["observed"] == entry["predicted"]
        entry["scored_share_last10"] = {
            ax: _m([float(r["scored"][ax]) for run in runs for r in run[60:70]]) for ax in AXES}
        entry["read_share_window"] = {
            ax: _m([float(bool(r["read"] and r["read"][ax])) for run in runs for r in run[32:45]])
            for ax in ("E", "I", "S")}
        entry["beh_confidence_last"] = _m([run[-1]["beh_confidence"] or 0.0 for run in runs])
        verdicts = {}
        for run in runs:
            for r in run[INT_START:INT_END]:
                key = f"{r['verdict']}/{r['action']}"
                verdicts[key] = verdicts.get(key, 0) + 1
        entry["window_verdicts"] = verdicts
        entry["window_risk_max"] = max(r["risk"] for run in runs for r in run[INT_START:INT_END])
        entry["obs_sources"] = sorted({r["obs_source"] for run in runs for r in run[10:]})
        out["conditions"][name] = entry
    pre = [e for e in out["conditions"].values() if not e["is_control"] and not e["post_review"]]
    post = [e for e in out["conditions"].values() if not e["is_control"] and e["post_review"]]
    out["pre_run_predictions"] = {"n": len(pre), "matched": sum(e["matches_prediction"] for e in pre)}
    out["post_review_conditions"] = {"n": len(post), "matched": sum(e["matches_prediction"] for e in post)}
    return out


def render(summary: dict) -> str:
    sign = {1: "+", -1: "-", 0: "0"}
    lines = [
        f"behavioral_sensor_repair_v1: {bool(summary.get('behavioral_sensor_repair_v1', False))}",
        f"strict retest (identical inputs replayed, every field equal): {summary['retest_identical']}",
        f"movement threshold: |mean change| >= {summary['move_threshold']} and > 2 se",
        "",
    ]
    hdr = f"{'condition':22s} {'pred EIS':8s} {'obs EIS':8s} ok  " + "  ".join(
        f"{ax + ' d(se)/rec/t½':>26s}" for ax in AXES)
    lines.append(hdr)
    for name, e in summary["conditions"].items():
        cells = []
        for ax in AXES:
            a = e["axes"][ax]
            t = "-" if a["steps_to_half"] is None else str(a["steps_to_half"])
            cells.append(f"{a['during_mean']:+.4f}({a['during_se']:.4f})/{a['recovery_mean']:+.4f}/{t:>2s}")
        p = "".join(sign[e["predicted"][x]] for x in "EIS")
        o = "".join(sign[e["observed"][x]] for x in "EIS")
        lines.append(f"{name:22s} {p:8s} {o:8s} {'y' if e['matches_prediction'] else 'N':3s} "
                     + "  ".join(f"{c:>26s}" for c in cells))
    lines.append("")
    lines.append("axes holding a recent reading (share of the last 10 check-ins), and state confidence")
    for name in CONTROLS.values():
        e = summary["conditions"].get(name)
        if e:
            lines.append(f"  {name:12s} " + "  ".join(f"{ax}={e['scored_share_last10'][ax]:.2f}" for ax in AXES)
                         + f"  confidence={e['beh_confidence_last']:.3f}  sources={e['obs_sources']}")
    lines.append("")
    lines.append(f"pre-run predictions matched: {summary['pre_run_predictions']}; "
                 f"post-review conditions matched: {summary['post_review_conditions']}")
    lines.append("verdict/action over intervention-window check-ins, conditions with anything but safe/proceed:")
    for name, e in summary["conditions"].items():
        if set(e["window_verdicts"]) != {"safe/proceed"}:
            lines.append(f"  {name:22s} {e['window_verdicts']}")
    return "\n".join(lines)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--seeds", type=int, default=12)
    ap.add_argument("--jobs", type=int, default=4)
    ap.add_argument("--only", nargs="*", help="Run only these conditions (controls are added)")
    ap.add_argument("--out", help="Write the raw per-step streams as JSON")
    ap.add_argument("--summary", help="Write the summary as JSON")
    ap.add_argument("--worker", nargs="+", metavar="ARG", help=argparse.SUPPRESS)
    args = ap.parse_args()

    if args.worker:
        _worker(args.worker[0], int(args.worker[1]), args.worker[2:])
        return 0

    sys.path.insert(0, str(REPO))
    from tests.eisv_preservation_driver import strip_config_env

    names = list(PREDICTIONS)
    if args.only:
        keep = set(args.only) | set(CONTROLS.values())
        names = [n for n in names if n in keep]
    env = strip_config_env(dict(os.environ))
    if "UNITARES_BEHAVIORAL_SENSOR_REPAIR_V1" in os.environ:
        env["UNITARES_BEHAVIORAL_SENSOR_REPAIR_V1"] = os.environ["UNITARES_BEHAVIORAL_SENSOR_REPAIR_V1"]
    env["PYTHONPATH"] = str(REPO)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    chunks = [names[k::args.jobs] for k in range(args.jobs)]

    with tempfile.TemporaryDirectory() as tmp:
        def run(k: int) -> dict:
            if not chunks[k]:
                return {}
            raw = str(Path(tmp) / f"chunk{k}.json")
            err = Path(tmp) / f"chunk{k}.err"
            with err.open("w") as fh:
                proc = subprocess.run(
                    [sys.executable, str(Path(__file__).resolve()), "--worker", raw, str(args.seeds),
                     *chunks[k]],
                    env=env, cwd=str(REPO), stdout=subprocess.DEVNULL, stderr=fh,
                )
            if proc.returncode != 0:
                raise SystemExit(f"worker {k} failed with exit {proc.returncode}:\n"
                                 + err.read_text()[-3000:])
            return json.loads(Path(raw).read_text())

        results: dict = {}
        with ThreadPoolExecutor(max_workers=args.jobs) as pool:
            for part in pool.map(run, range(args.jobs)):
                results.update(part)

    summary = summarize(results)
    if args.out:
        Path(args.out).write_text(json.dumps(results))
    if args.summary:
        Path(args.summary).write_text(json.dumps(summary, indent=1, sort_keys=True))
    print(render(summary))
    return 0


if __name__ == "__main__":
    sys.exit(main())
