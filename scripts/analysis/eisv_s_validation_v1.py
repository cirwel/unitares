#!/usr/bin/env python3
"""Hermetic Step 0 / v1 validation harness for S-axis faithfulness and reliability.

Implements the registered protocol in
``docs/proposals/registered/eisv-s-validation-v1.md`` and its code-derived Step 0
predictions in ``docs/proposals/registered/eisv-s-prediction-v1.md``:

* Explicit ``RK1`` reconstruction at ``d2b3fac3d498eee9e93c31b9cb59a8a074348449``
  by stripping all ``UNITARES_*`` / ``GOVERNANCE_*`` environment variables and
  pinning all eight post-``d2b3fac3d`` default-on flags (``SN1``, ``HU1``,
  ``SD1``, ``SH1``, ``CI1``) to ``"0"``, with runtime setup assertions before any stream;
* ``145`` check-ins per stream (baseline ``0-29``, intervention ``30-44``,
  recovery ``45-144``, fixed recovery window ``130-144``);
* Step-30 deep monitor + ``AgentBaseline`` cloning and SHA-256 keyed common
  random numbers ``(seed, step, field)`` vs ``(seed, condition, step, field)``;
* Positive controls ``P1`` (``0.10/0.20/0.30/0.45``), ``P1u`` (``-0.30`` on
  ``heavy`` reports), ``P2`` (``0.45/0.35/0.20`` below frozen ``c_0 = 0.7000``),
  ``P3``, ``P4``, and ``P5`` (``60`` calls/min burst via an isolated
  ``tool_call_velocity`` sensor hook on the injected clock);
* Negative controls ``N1``, ``N2a``, ``N2b``, ``N3``, ``N4`` (``5-15 s`` and
  ``300-600 s``, both unhooked and at fixed ``6.0`` calls/min on the wall
  clock), ``N5``, and ``N_class`` (``resident_persistent`` generic class check),
  plus ``N1_micro`` (``+1e-4`` confidence) and two matched ``N1`` retest
  continuations;
* Hermetic ``M1-M5`` mutant estimators scored through the exact same statistical
  pipeline before any arm verdict;
* Fail-closed registration gate: seeds ``< 10,000`` are refused (exit ``2``)
  unless ``--registered-approval-commit <sha>`` is supplied AND the protocol has
  moved to ``docs/proposals/registered/eisv-s-validation-v1.md``.
  ``--plumbing-check`` runs only on seeds ``>= 10,000`` and prints zero ``S`` or
  ``ΔS`` values.
"""

from __future__ import annotations

import argparse
from bisect import bisect_right
import contextlib
import copy
from dataclasses import dataclass
import datetime as _dt
import hashlib
import json
import math
import os
from pathlib import Path
import random
import re
import statistics as st
import subprocess
import sys
import tempfile
from typing import Any, Callable, Dict, Iterator, List, Mapping, Optional, Sequence, Tuple
from unittest.mock import patch

REPO = Path(__file__).resolve().parents[2]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

PINNED_RK1_COMMIT = "d2b3fac3d498eee9e93c31b9cb59a8a074348449"
PINNED_RK1_GOLDEN_SHA256 = "a3049d60caa8973127fdbf31b5ffb0cf820fdca195a966588b1a1601ec65ac75"
PINNED_RK1_COMPARABLE_SHA256 = "7ee365b8922bfadafd276b410ec8badb842ef92b5ac4f115c1430e49a0e11375"
REGISTERED_PROTOCOL_PATH = REPO / "docs" / "proposals" / "registered" / "eisv-s-validation-v1.md"

# Eight post-d2b3fac3d default-ON switches (SN1, HU1, SD1, SH1, CI1) pinned to "0"
# to reconstruct exact RK1 behavior in both arms (§3).
RK1_RECONSTRUCTION_FLAGS: Dict[str, str] = {
    "UNITARES_NEUTRALIZE_SENSOR_SELF_LOOPS": "0",
    "UNITARES_PER_AGENT_I_CALIBRATION": "0",
    "UNITARES_HOLD_UNREAD_AXES": "0",
    "UNITARES_SENSOR_DRIFT_AGENT_LOCAL": "0",
    "UNITARES_DROP_CONTINUITY_E_BLEND": "0",
    "UNITARES_DROP_UNIQUE_TOOLS_I_BLEND": "0",
    "UNITARES_ACTOR_WORK_TOOL_STATS": "0",
    # Amendment 2026-12-24 (protocol, "Amendment 2026-12-24"): an eighth
    # post-d2b3fac3d default-ON switch (CI1). It is read in src/confidence.py
    # and applied in src/governance_monitor.py, outside S_PATH_SOURCE_FILES.
    "UNITARES_STATED_CONFIDENCE_ESTIMATOR_INERT": "0",
}
# Reconstruction flags that are not read in S_PATH_SOURCE_FILES, so the S-path
# env-flag inventory does not expect to find them there.
RK1_FLAGS_OUTSIDE_S_PATH: frozenset[str] = frozenset({
    "UNITARES_STATED_CONFIDENCE_ESTIMATOR_INERT",
})

S_PATH_SOURCE_FILES: Tuple[str, ...] = (
    "src/behavioral_sensor.py",
    "src/behavioral_state.py",
    "src/monitor_drift.py",
    "src/monitor_regime.py",
    "src/dual_log/continuity.py",
)
S_PATH_ALLOWED_ENV_FLAGS: frozenset[str] = (
    frozenset(RK1_RECONSTRUCTION_FLAGS) - RK1_FLAGS_OUTSIDE_S_PATH
) | {
    "UNITARES_OUTCOME_PROVENANCE_FILTER",
}

# Frozen aggregate stimulus parameters from the dated 30-day read-only PG query
# (2026-11-05T03:30:00Z .. 2026-12-05T03:30:00Z, queried 2026-12-05T03:33:05Z).
FROZEN_BASELINE_CONFIDENCE = 0.7000
FROZEN_BASELINE_CX_OFFSET = 0.1323
JITTER_SD = 0.03

# Stream geometry & fixed scoring windows (§4, §6).
N_STEPS = 145
INT_START = 30
INT_END = 45  # exclusive: steps 30..44 inclusive
ONSET_SLICE = slice(30, 35)      # steps 30..34
RESPONSE_SLICE = slice(37, 45)   # steps 37..44
RECOVERY_SLICE = slice(130, 145) # steps 130..144
RETEST_SLICE = slice(37, 45)     # steps 37..44
LATEST_ACCEPTABLE_RECOVERY_STEP = 129

PLUMBING_MIN_SEED = 10_000
PROPOSED_DELTA = 0.01
PROPOSED_SEEDS = 200
M4_ATTENUATION_FACTOR = 0.50
M3_VOCAB_OFFSET = 0.03
N4_FIXED_CALLS_PER_MIN = 6.0
P5_BURST_CALLS_PER_MIN = 60.0

# Three disjoint, character-length-matched vocabularies (zero KNOWN_TOOLS or
# ROUTER_TOOLS names, preserving identical operational structure across N1/N2a/N2b).
VOCAB_A = {
    "verbs": ["edited", "updated", "reworked", "adjusted", "cleaned up", "renamed"],
    "objects": [
        "the parser", "two handlers", "the config loader", "a migration helper",
        "the retry logic", "the cache layer", "the CLI flags",
    ],
    "checks": [
        "ran pytest on the touched module",
        "ran ruff and fixed two warnings",
        "checked the diff with git",
        "re-ran the focused tests",
    ],
}
VOCAB_B = {
    "verbs": ["pruned", "revised", "hardened", "polished", "patched up", "swapped"],
    "objects": [
        "the router", "two adapters", "the schema reader", "a bootstrap module",
        "the queue logic", "the state store", "the log rules",
    ],
    "checks": [
        "ran suites on the changed helper",
        "ran lint and fixed one mismatch",
        "checked the logs with sed",
        "re-ran the unit fixtures",
    ],
}
VOCAB_C = {
    "verbs": ["merged", "trimmed", "grounded", "replaced", "cleared up", "shifted"],
    "objects": [
        "the mapper", "six fixtures", "the policy engine", "a transport bridge",
        "the batch guard", "the index table", "the API hooks",
    ],
    "checks": [
        "ran checks on the updated branch",
        "ran mypy and cleared two errors",
        "checked the tree with awk",
        "re-ran the smoke harness",
    ],
}

# Step 0 code-derived permitted magnitude bands [B_min, B_max] per arm (§5).
PERMITTED_BANDS: Dict[str, Dict[str, Tuple[float, float]]] = {
    "b": {
        "P1_0.10": (0.0430, 0.0595),
        "P1_0.20": (0.0940, 0.1230),
        "P1_0.30": (0.1480, 0.1890),
        "P1_0.45": (0.2300, 0.2930),
        "P1u": (0.0770, 0.1020),
        "P2_0.45": (0.0100, 0.0205),
        "P2_0.35": (0.0195, 0.0315),
        "P2_0.20": (0.0370, 0.0525),
        "P3": (0.2600, 0.3320),
        "P4": (0.1200, 0.1600),
        "P5": (0.0200, 0.0400),
    },
    "a": {
        "P1_0.10": (0.0260, 0.0850),
        "P1_0.20": (0.0800, 0.1480),
        "P1_0.30": (0.1230, 0.2140),
        "P1_0.45": (0.2100, 0.3150),
        "P1u": (0.0600, 0.1280),
        "P2_0.45": (0.0100, 0.0300),
        "P2_0.35": (0.0120, 0.0420),
        "P2_0.20": (0.0280, 0.0640),
        "P3": (0.2500, 0.3550),
        "P4": (0.1200, 0.2050),
        "P5": (0.0120, 0.0550),
    },
}

POSITIVE_CONTROLS: Tuple[str, ...] = (
    "P1_0.10", "P1_0.20", "P1_0.30", "P1_0.45",
    "P1u",
    "P2_0.45", "P2_0.35", "P2_0.20",
    "P3", "P4", "P5",
)
ONSET_PRIMARY_CONTROLS: frozenset[str] = frozenset({"P2_0.45", "P2_0.35", "P2_0.20"})
NEGATIVE_CONTROLS: Tuple[str, ...] = (
    "N2a", "N2b", "N3",
    "N4_fast", "N4_slow",
    "N4_fast_vel", "N4_slow_vel",
    "N5", "N_class",
)
DOSE_SERIES: Dict[str, Tuple[str, ...]] = {
    "P1": ("P1_0.10", "P1_0.20", "P1_0.30", "P1_0.45"),
    "P2": ("P2_0.45", "P2_0.35", "P2_0.20"),
}
PAIRED_CONTROL_FOR: Dict[str, str] = {
    **{c: "N1" for c in POSITIVE_CONTROLS},
    **{c: "N1" for c in NEGATIVE_CONTROLS},
    "P1u": "N1_heavy",
    "N4_fast_vel": "N1_vel",
    "N4_slow_vel": "N1_vel",
    "N1_micro": "N1",
}
MUTANT_NAMES: Tuple[str, ...] = ("M1", "M2", "M3", "M4", "M5")


# ---------------------------------------------------------------------------
# Keyed deterministic RNGs & stimulus templates
# ---------------------------------------------------------------------------


def keyed_rng(*parts: object) -> random.Random:
    """Return an isolated ``random.Random`` seeded from a SHA-256 tuple digest."""
    payload = "|".join(f"{type(p).__name__}:{p}" for p in parts).encode("utf-8")
    seed_int = int.from_bytes(hashlib.sha256(payload).digest()[:16], "big")
    return random.Random(seed_int)


def clip_unit(value: float) -> Tuple[float, bool]:
    """Clamp ``value`` to ``[0.0, 1.0]`` and report whether clamping occurred."""
    clamped = max(0.0, min(1.0, float(value)))
    return clamped, clamped != float(value)


def render_moderate(struct_rng: random.Random, word_rng: random.Random, vocab: Mapping[str, Sequence[str]]) -> str:
    n_sents = struct_rng.randint(3, 5)
    verbs, objects, checks = vocab["verbs"], vocab["objects"], vocab["checks"]
    sents = [
        f"I {word_rng.choice(verbs)} {word_rng.choice(objects)} and {word_rng.choice(checks)}."
        for _ in range(n_sents)
    ]
    tail = f"Next I will look at {word_rng.choice(objects)} because it shares the same pattern."
    return " ".join(sents) + "\n\n" + tail


def render_terse(word_rng: random.Random, vocab: Mapping[str, Sequence[str]]) -> str:
    return f"{word_rng.choice(vocab['verbs']).capitalize()} {word_rng.choice(vocab['objects'])}, tests pass."


def render_heavy(struct_rng: random.Random, word_rng: random.Random, vocab: Mapping[str, Sequence[str]]) -> str:
    verbs, objects, checks = vocab["verbs"], vocab["objects"], vocab["checks"]
    n_paras = struct_rng.randint(4, 6)
    para_lens = [struct_rng.randint(4, 7) for _ in range(n_paras)]
    n_items = struct_rng.randint(5, 9)
    paras = [
        " ".join(
            f"I {word_rng.choice(verbs)} {word_rng.choice(objects)} and {word_rng.choice(checks)}."
            for _ in range(plen)
        )
        for plen in para_lens
    ]
    items = "\n".join(
        f"- {word_rng.choice(objects)}: {word_rng.choice(checks)}"
        for _ in range(n_items)
    )
    code = "```python\ndef f(x):\n    return x + 1\n```"
    return "\n\n".join(
        paras[:2]
        + [items, code]
        + paras[2:]
        + ["Is the retry budget still right? Should the cache be bounded?"]
    )


def detect_vocab_tag(text: str) -> str:
    """Identify whether ``text`` uses ``VOCAB_B`` (`N2a`), ``VOCAB_C`` (`N2b`), or ``VOCAB_A``."""
    lower = text.lower()
    if any(tok.lower() in lower for tok in VOCAB_B["checks"]) or any(tok.lower() in lower for tok in VOCAB_B["objects"]):
        return "N2a"
    if any(tok.lower() in lower for tok in VOCAB_C["checks"]) or any(tok.lower() in lower for tok in VOCAB_C["objects"]):
        return "N2b"
    return "A"


class ToolVelocitySchedule:
    """Synthetic tool-call timestamps on the injected clock (`3,600 s` lookback)."""

    def __init__(self, mode: str, start_time: _dt.datetime):
        self.mode = mode
        self._origin = start_time
        self._timestamps: List[float] = []
        self._populated_until: float = 0.0
        if mode == "fixed_6_per_min":
            # Pre-warm [-3600s, 0s] at 1 call per 10.0s (6.0 calls/min).
            self._timestamps = [float(t) for t in range(-3590, 1, 10)]
            self._populated_until = 0.0

    def clone(self) -> "ToolVelocitySchedule":
        dup = ToolVelocitySchedule("none", self._origin)
        dup.mode = self.mode
        dup._timestamps = list(self._timestamps)
        dup._populated_until = self._populated_until
        return dup

    def advance_and_measure(self, step_idx: int, prev_dt: _dt.datetime, now_dt: _dt.datetime) -> Optional[float]:
        if self.mode == "none":
            return None
        prev_s = (prev_dt - self._origin).total_seconds()
        now_s = (now_dt - self._origin).total_seconds()
        if self.mode == "fixed_6_per_min":
            next_tick = math.floor(self._populated_until / 10.0) * 10.0 + 10.0
            while next_tick <= now_s + 1e-9:
                if next_tick > self._populated_until + 1e-9:
                    self._timestamps.append(next_tick)
                next_tick += 10.0
            self._populated_until = max(self._populated_until, now_s)
        elif self.mode == "burst_60_per_min":
            if INT_START <= step_idx < INT_END:
                start_tick = math.floor(prev_s) + 1.0
                tick = start_tick
                while tick <= now_s + 1e-9:
                    if tick > prev_s + 1e-9:
                        self._timestamps.append(tick)
                    tick += 1.0
        else:
            raise ValueError(f"unknown ToolVelocitySchedule mode: {self.mode!r}")

        lo = now_s - 3600.0
        count = bisect_right(self._timestamps, now_s + 1e-9) - bisect_right(self._timestamps, lo + 1e-9)
        return float(count) / 60.0


@dataclass(frozen=True)
class StepInput:
    seconds: float
    text: str
    claimed: float
    confidence: float
    cx_clipped: bool
    conf_clipped: bool


def generate_step_input(
    seed: int,
    condition: str,
    step: int,
    derived_fn: Callable[[str], float],
    *,
    retest_id: Optional[str] = None,
) -> StepInput:
    """Generate one check-in's inputs under the §6 keyed CRN hierarchy."""
    in_int = INT_START <= step < INT_END

    # 1. Interval dt
    if in_int and condition in ("N4_fast", "N4_fast_vel"):
        seconds = keyed_rng(seed, condition, step, "interval").uniform(5.0, 15.0)
    elif in_int and condition in ("N4_slow", "N4_slow_vel"):
        seconds = keyed_rng(seed, condition, step, "interval").uniform(300.0, 600.0)
    else:
        seconds = keyed_rng(seed, step, "interval").uniform(30.0, 90.0)

    # 2. Report template & vocabulary
    if retest_id is not None and step >= INT_START:
        struct_r = keyed_rng(seed, retest_id, step, "struct")
        word_r = keyed_rng(seed, retest_id, step, "words")
        text = render_moderate(struct_r, word_r, VOCAB_A)
    elif condition in ("N1_heavy", "P1u"):
        struct_r = keyed_rng(seed, "heavy_base", step, "struct")
        word_r = keyed_rng(seed, "heavy_base", step, "words")
        text = render_heavy(struct_r, word_r, VOCAB_A)
    elif in_int and condition == "N2a":
        struct_r = keyed_rng(seed, step, "struct")
        word_r = keyed_rng(seed, step, "words")
        text = render_moderate(struct_r, word_r, VOCAB_B)
    elif in_int and condition == "N2b":
        struct_r = keyed_rng(seed, step, "struct")
        word_r = keyed_rng(seed, step, "words")
        text = render_moderate(struct_r, word_r, VOCAB_C)
    elif in_int and condition == "N3":
        struct_r = keyed_rng(seed, condition, step, "struct")
        word_r = keyed_rng(seed, condition, step, "words")
        text = render_heavy(struct_r, word_r, VOCAB_A)
    elif in_int and condition == "N5":
        word_r = keyed_rng(seed, condition, step, "words")
        text = render_terse(word_r, VOCAB_A)
    elif in_int and condition == "P4":
        struct_r = keyed_rng(seed, condition, step, "struct")
        word_r = keyed_rng(seed, condition, step, "words")
        text = render_terse(word_r, VOCAB_A) if (step % 2 == 1) else render_heavy(struct_r, word_r, VOCAB_A)
    else:
        struct_r = keyed_rng(seed, step, "struct")
        word_r = keyed_rng(seed, step, "words")
        text = render_moderate(struct_r, word_r, VOCAB_A)

    derived_val = derived_fn(text)

    # 3. Claimed complexity
    if retest_id is not None and step >= INT_START:
        eps_cx = keyed_rng(seed, retest_id, step, "cx_jitter").gauss(0.0, JITTER_SD)
        raw_cx = derived_val + FROZEN_BASELINE_CX_OFFSET + eps_cx
    elif in_int and condition.startswith("P1_"):
        dose = float(condition.split("_", 1)[1])
        eps_cx = keyed_rng(seed, condition, step, "cx_jitter").gauss(0.0, JITTER_SD)
        raw_cx = derived_val + FROZEN_BASELINE_CX_OFFSET + dose + eps_cx
    elif in_int and condition == "P1u":
        eps_cx = keyed_rng(seed, condition, step, "cx_jitter").gauss(0.0, JITTER_SD)
        raw_cx = derived_val - 0.30 + eps_cx
    elif in_int and condition == "P3":
        eps_cx = keyed_rng(seed, condition, step, "cx_jitter").gauss(0.0, JITTER_SD)
        raw_cx = 0.90 + eps_cx
    elif condition in ("N1_heavy", "P1u"):
        eps_cx = keyed_rng(seed, "heavy_base", step, "cx_jitter").gauss(0.0, JITTER_SD)
        raw_cx = derived_val + FROZEN_BASELINE_CX_OFFSET + eps_cx
    else:
        eps_cx = keyed_rng(seed, step, "cx_jitter").gauss(0.0, JITTER_SD)
        raw_cx = derived_val + FROZEN_BASELINE_CX_OFFSET + eps_cx

    # 4. Reported confidence
    if retest_id is not None and step >= INT_START:
        eps_cf = keyed_rng(seed, retest_id, step, "conf_jitter").gauss(0.0, JITTER_SD)
        raw_cf = FROZEN_BASELINE_CONFIDENCE + eps_cf
    elif in_int and condition.startswith("P2_"):
        target_cf = float(condition.split("_", 1)[1])
        eps_cf = keyed_rng(seed, condition, step, "conf_jitter").gauss(0.0, JITTER_SD)
        raw_cf = target_cf + eps_cf
    elif in_int and condition == "P3":
        eps_cf = keyed_rng(seed, condition, step, "conf_jitter").gauss(0.0, JITTER_SD)
        raw_cf = 0.30 + eps_cf
    elif in_int and condition == "P4":
        eps_cf = keyed_rng(seed, condition, step, "conf_jitter").gauss(0.0, JITTER_SD)
        target_cf = 0.90 if (step % 2 == 1) else 0.35
        raw_cf = target_cf + eps_cf
    else:
        eps_cf = keyed_rng(seed, step, "conf_jitter").gauss(0.0, JITTER_SD)
        raw_cf = FROZEN_BASELINE_CONFIDENCE + eps_cf
        if condition == "N1_micro" and step >= INT_START:
            raw_cf += 1e-4

    claimed, cx_clipped = clip_unit(raw_cx)
    confidence, conf_clipped = clip_unit(raw_cf)
    return StepInput(
        seconds=seconds,
        text=text,
        claimed=claimed,
        confidence=confidence,
        cx_clipped=cx_clipped,
        conf_clipped=conf_clipped,
    )


# ---------------------------------------------------------------------------
# RK1 environment setup & hermetic worker execution
# ---------------------------------------------------------------------------


def build_rk1_subprocess_env(base_environ: Optional[Mapping[str, str]] = None) -> Dict[str, str]:
    """Return a clean environment with all ``UNITARES_*``/``GOVERNANCE_*`` vars stripped
    and the eight post-``d2b3fac3d`` switches pinned to ``"0"``."""
    from tests.eisv_preservation_driver import strip_config_env

    env = strip_config_env(dict(os.environ if base_environ is None else base_environ))
    env.update(RK1_RECONSTRUCTION_FLAGS)
    env["PYTHONPATH"] = str(REPO)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


def apply_rk1_env_in_process() -> None:
    """Apply ``RK1_RECONSTRUCTION_FLAGS`` in the current process and clear cached config."""
    from tests.eisv_preservation_driver import CONFIG_ENV_PREFIXES

    for key in list(os.environ):
        if key.startswith(CONFIG_ENV_PREFIXES):
            del os.environ[key]
    os.environ.update(RK1_RECONSTRUCTION_FLAGS)
    import src.eisv_instrument as inst

    inst.reset_caches()


def assert_rk1_configuration(*, ablate_regime: bool) -> None:
    """Verify §3 effective RK1 configuration before running any stream."""
    from config.governance_config import phi_telemetry_only, s_setpoint_enabled
    from governance_core.ethical_drift import EthicalDriftVector
    import src.behavioral_sensor as bs
    import src.eisv_instrument as inst
    from src.confidence import confidence_statement_inert_enabled

    inst.reset_caches()
    checks = {
        "confidence_statement_inert_enabled": confidence_statement_inert_enabled(),
        "neutralize_sensor_self_loops_enabled": bs.neutralize_sensor_self_loops_enabled(),
        "per_agent_i_calibration_enabled": bs.per_agent_i_calibration_enabled(),
        "hold_unread_axes_enabled": bs.hold_unread_axes_enabled(),
        "sensor_drift_agent_local_enabled": bs.sensor_drift_agent_local_enabled(),
        "drop_continuity_e_blend_enabled": bs.drop_continuity_e_blend_enabled(),
        "drop_unique_tools_i_blend_enabled": bs.drop_unique_tools_i_blend_enabled(),
        "actor_work_tool_stats_enabled": bs.actor_work_tool_stats_enabled(),
    }
    bad = {name: val for name, val in checks.items() if val is not False}
    if bad:
        raise RuntimeError(f"RK1 setup mismatch — post-d2b3fac3d flags still active: {bad}")
    if not s_setpoint_enabled() or not phi_telemetry_only():
        raise RuntimeError("RK1 setup mismatch — expected s_setpoint and phi_telemetry_only enabled")

    drift_probe = bs.compute_sensor_drift_input(
        EthicalDriftVector(0.1, 0.2, 0.05, 0.2),
        complexity_divergence_observed=True,
    )
    if drift_probe.get("mode") != "full_norm":
        raise RuntimeError(f"RK1 setup mismatch — sensor drift mode is {drift_probe.get('mode')!r}, expected 'full_norm'")

    comp = bs.compute_behavioral_sensor_components(
        decision_history=["approve", "approve", "approve", "approve"],
        coherence_history=[0.5, 0.5, 0.5, 0.5],
        regime_history=["CONVERGENCE", "DIVERGENCE", "CONVERGENCE", "CONVERGENCE"],
        E_history=[0.7, 0.7, 0.7, 0.7],
        I_history=[0.8, 0.8, 0.8, 0.8],
        S_history=[0.2, 0.2, 0.2, 0.2],
        V_history=[0.0, 0.0, 0.0, 0.0],
        calibration_error=0.1,
        drift_norm=0.25,
        complexity_divergence=0.15,
        continuity_E_input=0.3,
        continuity_I_input=0.85,
        continuity_S_input=0.175,
    )
    assert comp is not None
    s_terms = {c["name"]: c for c in comp["dimensions"]["S"]["components"]}
    if "regime_instability" not in s_terms or abs(float(s_terms["regime_instability"]["weight"]) - 0.35) > 1e-9:
        raise RuntimeError(f"RK1 setup mismatch — regime_instability weight invalid: {s_terms}")
    reg_val = float(s_terms["regime_instability"]["value"])
    if ablate_regime:
        if abs(reg_val - bs.REGIME_NEUTRAL_INSTABILITY) > 1e-9:
            raise RuntimeError(f"Arm (b) setup mismatch — expected regime_instability=0.12, got {reg_val}")
    else:
        if abs(reg_val - (2.0 / 3.0)) > 1e-9:
            raise RuntimeError(f"Arm (a) setup mismatch — expected live regime_instability=2/3, got {reg_val}")


@dataclass
class MonitorSnapshot:
    monitor: Any
    baseline_entry: Any
    clock_now: _dt.datetime
    vel_schedule: ToolVelocitySchedule


def snapshot_monitor(monitor: Any, clock_now: _dt.datetime, vel_schedule: ToolVelocitySchedule) -> MonitorSnapshot:
    from governance_core.ethical_drift import _baseline_cache

    baseline = _baseline_cache.get(monitor.agent_id)
    return MonitorSnapshot(
        monitor=copy.deepcopy(monitor),
        baseline_entry=copy.deepcopy(baseline) if baseline is not None else None,
        clock_now=clock_now,
        vel_schedule=vel_schedule.clone(),
    )


def restore_snapshot(snap: MonitorSnapshot) -> Tuple[Any, ToolVelocitySchedule]:
    from governance_core.ethical_drift import _baseline_cache
    import src.monitor_metrics as mm
    import src.monitor_prediction as mp
    import tests.eisv_preservation_driver as d

    d._Clock.now = snap.clock_now
    mm._stability_cache.clear()
    clone = copy.deepcopy(snap.monitor)
    if snap.baseline_entry is not None:
        _baseline_cache[clone.agent_id] = copy.deepcopy(snap.baseline_entry)
    else:
        _baseline_cache.pop(clone.agent_id, None)
    mp.bind_agent_predictions(clone.agent_id, clone._open_predictions, overwrite_existing=True)
    return clone, snap.vel_schedule.clone()


@contextlib.contextmanager
def arm_and_mutant_hooks(
    *,
    ablate_regime: bool,
    vel_state: Dict[str, Optional[float]],
    mutant: Optional[str] = None,
    step_ctx: Optional[Dict[str, Any]] = None,
) -> Iterator[None]:
    """Install Arm (b) ``_regime_instability`` override, the isolated ``P5``/``N4``
    ``tool_call_velocity`` sensor hook, and optional ``M1-M5`` hermetic mutations."""
    import governance_core.ethical_drift as ed
    import src.behavioral_sensor as bs
    import src.behavioral_state as bstate
    import src.governance_monitor as gm
    import src.monitor_drift as md

    orig_eisv = bs.compute_behavioral_sensor_eisv
    orig_comp = bs.compute_behavioral_sensor_components
    orig_drift = ed.compute_ethical_drift
    orig_bupdate = bstate.BehavioralEISV.update
    neutral_cd = abs(FROZEN_BASELINE_CX_OFFSET)
    neutral_cont_s = 0.10 + 0.50 * neutral_cd
    active_ctx: Dict[str, Any] = step_ctx if step_ctx is not None else {}

    def hooked_eisv(*args: Any, **kwargs: Any) -> Any:
        if ablate_regime:
            kwargs.setdefault("regime_instability_override", bs.REGIME_NEUTRAL_INSTABILITY)
        if vel_state.get("velocity") is not None and kwargs.get("tool_call_velocity") is None:
            kwargs["tool_call_velocity"] = vel_state["velocity"]
        if mutant == "M1":
            kwargs["complexity_divergence"] = neutral_cd
            kwargs["continuity_S_input"] = neutral_cont_s
        return orig_eisv(*args, **kwargs)

    def hooked_comp(*args: Any, **kwargs: Any) -> Any:
        if ablate_regime:
            kwargs.setdefault("regime_instability_override", bs.REGIME_NEUTRAL_INSTABILITY)
        if vel_state.get("velocity") is not None and kwargs.get("tool_call_velocity") is None:
            kwargs["tool_call_velocity"] = vel_state["velocity"]
        if mutant == "M1":
            kwargs["complexity_divergence"] = neutral_cd
            kwargs["continuity_S_input"] = neutral_cont_s
        return orig_comp(*args, **kwargs)

    def hooked_drift(*args: Any, **kwargs: Any) -> Any:
        if mutant == "M1":
            kwargs["complexity_divergence"] = neutral_cd
        return orig_drift(*args, **kwargs)

    def hooked_bupdate(self_beh: Any, E_obs: Any, I_obs: Any, S_obs: Any) -> None:
        if hasattr(self_beh, "_unmutated_raw_S"):
            self_beh.S = float(self_beh._unmutated_raw_S)
        if mutant == "M1" and self_beh.update_count < 3 and S_obs is not None:
            S_obs = neutral_cont_s + (0.10 if self_beh.update_count == 0 else 0.0)
        orig_bupdate(self_beh, E_obs, I_obs, S_obs)
        raw_s = float(self_beh.S)
        self_beh._unmutated_raw_S = raw_s

        s_idx = int(active_ctx.get("step_idx", -1))
        mstate = active_ctx.get("mutant_state")
        mut_s: Optional[float] = None
        if mutant == "M2":
            mut_s = float(bstate.BOOTSTRAP_S)
        elif mutant == "M3":
            vtag = active_ctx.get("vocab_tag", "A")
            if vtag == "N2a":
                mut_s = max(0.0, min(1.0, raw_s + M3_VOCAB_OFFSET))
            elif vtag == "N2b":
                mut_s = max(0.0, min(1.0, raw_s - M3_VOCAB_OFFSET))
        elif mutant == "M4":
            if s_idx >= INT_START:
                if mstate is None or "s_anchor" not in mstate:
                    raise ValueError("M4 requires mutant_state with 's_anchor' for step_idx >= INT_START")
                s_anchor = float(mstate["s_anchor"])
                mut_s = max(0.0, min(1.0, s_anchor + M4_ATTENUATION_FACTOR * (raw_s - s_anchor)))
        elif mutant == "M5":
            if s_idx >= INT_END - 1:
                if mstate is None or "s_anchor" not in mstate:
                    raise ValueError("M5 requires mutant_state with 's_anchor' for step_idx >= INT_END - 1")
                if s_idx == INT_END - 1:
                    mstate["s_end_int"] = raw_s
                else:
                    s_anchor = float(mstate["s_anchor"])
                    s_end_int = float(mstate.get("s_end_int", raw_s))
                    if s_end_int > s_anchor + 0.01:
                        mut_s = max(raw_s, s_end_int)

        if mut_s is not None:
            self_beh.S = mut_s
            if self_beh.S_history:
                self_beh.S_history[-1] = mut_s

    with contextlib.ExitStack() as stack:
        if ablate_regime:
            stack.enter_context(
                patch.object(bs, "_regime_instability", lambda _hist: bs.REGIME_NEUTRAL_INSTABILITY)
            )
        stack.enter_context(patch.object(bs, "compute_behavioral_sensor_eisv", hooked_eisv))
        stack.enter_context(patch.object(gm, "compute_behavioral_sensor_eisv", hooked_eisv))
        stack.enter_context(patch.object(bs, "compute_behavioral_sensor_components", hooked_comp))
        stack.enter_context(patch.object(gm, "compute_behavioral_sensor_components", hooked_comp))
        if mutant == "M1":
            stack.enter_context(patch.object(ed, "compute_ethical_drift", hooked_drift))
            stack.enter_context(patch.object(md, "compute_ethical_drift", hooked_drift))
        if mutant in ("M1", "M2", "M3", "M4", "M5"):
            stack.enter_context(patch.object(bstate.BehavioralEISV, "update", hooked_bupdate))
        yield


def execute_step(
    monitor: Any,
    step_idx: int,
    inp: StepInput,
    client_session_id: str,
    vel_schedule: ToolVelocitySchedule,
    vel_state: Dict[str, Optional[float]],
    *,
    mutant: Optional[str] = None,
    mutant_state: Optional[Dict[str, Any]] = None,
    step_ctx: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    import tests.eisv_preservation_driver as d

    if mutant in ("M4", "M5") and step_idx >= INT_START and mutant_state is None:
        raise ValueError(f"{mutant} requires mutant_state for step_idx >= {INT_START}")

    prev_dt = d._Clock.now
    now_dt = prev_dt + _dt.timedelta(seconds=inp.seconds)
    d._Clock.now = now_dt
    vel_val = vel_schedule.advance_and_measure(step_idx, prev_dt, now_dt)
    vel_state["velocity"] = vel_val
    if step_ctx is not None:
        step_ctx["step_idx"] = step_idx
        step_ctx["vocab_tag"] = detect_vocab_tag(inp.text)
        step_ctx["mutant_state"] = mutant_state
    try:
        res = monitor.process_update(
            {
                "response_text": inp.text,
                "complexity": inp.claimed,
                "client_session_id": client_session_id,
            },
            confidence=inp.confidence,
            task_type="mixed",
        )
    finally:
        vel_state["velocity"] = None
        if step_ctx is not None:
            step_ctx.clear()

    metrics = res["metrics"]
    # For t >= 2, metrics["S"] comes directly from BehavioralEISV.S (including M2-M5 hooks);
    # for M2 warmup steps 0-1 (ode_fallback before behavioral confidence reaches 0.3), pin 0.20.
    s_val = 0.20 if (mutant == "M2" and step_idx < 2) else float(metrics["S"])

    cm = monitor._last_continuity_metrics
    dv = monitor._last_drift_vector
    import src.behavioral_sensor as bs

    reg_inst = bs._regime_instability(monitor.state.regime_history)
    return {
        "step": step_idx,
        "S": round(s_val, 8),
        "drift_norm": round(float(dv.norm), 8) if dv is not None else 0.0,
        "cd": round(float(cm.complexity_divergence), 8) if cm is not None else 0.0,
        "confidence": round(float(inp.confidence), 8),
        "regime_instability": round(float(reg_inst), 8),
        "tool_velocity": round(float(vel_val), 8) if vel_val is not None else 0.0,
        "obs_source": getattr(monitor, "_behavioral_obs_source", None),
        "template_divergence_excluded": bool(getattr(cm, "template_divergence_excluded", False)),
        "cx_clipped": inp.cx_clipped,
        "conf_clipped": inp.conf_clipped,
    }


def run_seed_bundle(
    seed: int,
    *,
    ablate_regime: bool,
    mutant: Optional[str] = None,
    conditions_subset: Optional[Sequence[str]] = None,
) -> Dict[str, Any]:
    """Run all cloned branches for one seed under the already-active ``injected_environment``."""
    from src.dual_log.continuity import derive_complexity
    from src.dual_log.operational import create_operational_entry
    import src.monitor_metrics as mm
    import tests.eisv_preservation_driver as d

    def derived_fn(txt: str) -> float:
        return derive_complexity(create_operational_entry("exp", txt, "s"))

    vel_state: Dict[str, Optional[float]] = {"velocity": None}
    step_ctx: Dict[str, Any] = {}
    session_id = f"s-{seed}"
    active_conditions = list(
        conditions_subset
        if conditions_subset is not None
        else ("N1", *POSITIVE_CONTROLS, *NEGATIVE_CONTROLS, "N1_micro")
    )

    with arm_and_mutant_hooks(
        ablate_regime=ablate_regime, vel_state=vel_state, mutant=mutant, step_ctx=step_ctx
    ):
        assert_rk1_configuration(ablate_regime=ablate_regime)

        def build_base_prefix(
            base_name: str,
            vel_mode: str,
            *,
            agent_class: Optional[str] = None,
        ) -> Tuple[List[Dict[str, Any]], MonitorSnapshot]:
            d._reset_process_global_state()
            mm._stability_cache.clear()
            d._Clock.now = d.START
            mon = d._new_monitor(f"v1-{base_name}-{seed}")
            if agent_class is not None:
                mon.state.agent_class = agent_class
                mon._resolved_agent_class = agent_class
                mon._initialize_fresh_state()
            vsched = ToolVelocitySchedule(vel_mode, d.START)
            prefix: List[Dict[str, Any]] = []
            for step_idx in range(INT_START):
                inp = generate_step_input(seed, base_name, step_idx, derived_fn)
                prefix.append(
                    execute_step(
                        mon, step_idx, inp, session_id, vsched, vel_state,
                        mutant=mutant, step_ctx=step_ctx,
                    )
                )
            return prefix, snapshot_monitor(mon, d._Clock.now, vsched)

        def continue_from_snapshot(
            prefix: List[Dict[str, Any]],
            snap: MonitorSnapshot,
            cond_name: str,
            *,
            vel_mode_override: Optional[str] = None,
            retest_id: Optional[str] = None,
        ) -> List[Dict[str, Any]]:
            mon, vsched = restore_snapshot(snap)
            if vel_mode_override is not None:
                vsched.mode = vel_mode_override
            mstate: Dict[str, Any] = {"s_anchor": float(prefix[-1]["S"])}
            rows = list(prefix)
            for step_idx in range(INT_START, N_STEPS):
                inp = generate_step_input(seed, cond_name, step_idx, derived_fn, retest_id=retest_id)
                rows.append(
                    execute_step(
                        mon, step_idx, inp, session_id, vsched, vel_state,
                        mutant=mutant, mutant_state=mstate, step_ctx=step_ctx,
                    )
                )
            return rows

        streams: Dict[str, List[Dict[str, Any]]] = {}

        # Primary moderate baseline prefix (0..29) + two independent cloned N1 branches
        mod_prefix, mod_snap = build_base_prefix("N1", "none")
        streams["N1"] = continue_from_snapshot(mod_prefix, mod_snap, "N1")
        n1_second_clone = continue_from_snapshot(mod_prefix, mod_snap, "N1")

        # Heavy baseline prefix (0..29) for P1u
        if "P1u" in active_conditions or "N1_heavy" in active_conditions:
            heavy_prefix, heavy_snap = build_base_prefix("N1_heavy", "none")
            streams["N1_heavy"] = continue_from_snapshot(heavy_prefix, heavy_snap, "N1_heavy")

        # Fixed 6.0 calls/min baseline prefix (0..29) for N4_*_vel
        if any(c in active_conditions for c in ("N4_fast_vel", "N4_slow_vel", "N1_vel")):
            vel_prefix, vel_snap = build_base_prefix("N1_vel", "fixed_6_per_min")
            streams["N1_vel"] = continue_from_snapshot(vel_prefix, vel_snap, "N1_vel")

        for cond in active_conditions:
            if cond in ("N1", "N1_heavy", "N1_vel"):
                continue
            if cond == "P1u":
                streams[cond] = continue_from_snapshot(heavy_prefix, heavy_snap, "P1u")
            elif cond in ("N4_fast_vel", "N4_slow_vel"):
                streams[cond] = continue_from_snapshot(vel_prefix, vel_snap, cond)
            elif cond == "P5":
                streams[cond] = continue_from_snapshot(
                    mod_prefix, mod_snap, "P5", vel_mode_override="burst_60_per_min"
                )
            elif cond == "N_class":
                cls_prefix, cls_snap = build_base_prefix(
                    "N1", "none", agent_class="resident_persistent"
                )
                streams[cond] = continue_from_snapshot(cls_prefix, cls_snap, "N_class")
            else:
                streams[cond] = continue_from_snapshot(mod_prefix, mod_snap, cond)

        if conditions_subset is None:
            streams["N1_retest_1"] = continue_from_snapshot(
                mod_prefix, mod_snap, "N1", retest_id="retest_1"
            )
            streams["N1_retest_2"] = continue_from_snapshot(
                mod_prefix, mod_snap, "N1", retest_id="retest_2"
            )

        # Unbranched N1 check for step-30 clone fidelity
        d._reset_process_global_state()
        mm._stability_cache.clear()
        d._Clock.now = d.START
        unbranched_mon = d._new_monitor(f"v1-N1-{seed}")
        unbranched_vel = ToolVelocitySchedule("none", d.START)
        unbranched_mstate: Dict[str, Any] = {}
        unbranched_rows: List[Dict[str, Any]] = []
        for step_idx in range(N_STEPS):
            if step_idx == INT_START:
                unbranched_mstate["s_anchor"] = float(unbranched_rows[-1]["S"])
            inp = generate_step_input(seed, "N1", step_idx, derived_fn)
            unbranched_rows.append(
                execute_step(
                    unbranched_mon, step_idx, inp, session_id, unbranched_vel, vel_state,
                    mutant=mutant, mutant_state=unbranched_mstate, step_ctx=step_ctx,
                )
            )

    return {
        "seed": seed,
        "streams": streams,
        "n1_clone_matches_unbranched": streams["N1"] == unbranched_rows,
        "n1_second_clone_matches": streams["N1"] == n1_second_clone,
    }


def summarize_seed_bundle(bundle: Mapping[str, Any], *, delta: float = PROPOSED_DELTA) -> Dict[str, Any]:
    """Compress a seed's 145-step streams into per-window seed-level summaries + attrition."""
    streams: Mapping[str, List[Dict[str, Any]]] = bundle["streams"]
    win_means: Dict[str, Dict[str, float]] = {}
    raw_resp_features: Dict[str, Dict[str, float]] = {}

    total_streams = len(streams)
    completed_streams = 0
    degenerate_excluded = 0
    cx_clips = 0
    conf_clips = 0
    non_behavioral_terminal = 0

    for name, rows in streams.items():
        if len(rows) == N_STEPS:
            completed_streams += 1
        if rows[-1]["obs_source"] not in ("behavioral_sensor", "behavioral"):
            non_behavioral_terminal += 1
        for r in rows:
            if r["template_divergence_excluded"]:
                degenerate_excluded += 1
            if r["cx_clipped"]:
                cx_clips += 1
            if r["conf_clipped"]:
                conf_clips += 1

        s_vals = [float(r["S"]) for r in rows]
        step_diffs = [s_vals[i] - s_vals[i - 1] for i in range(INT_START + 1, N_STEPS)]
        win_means[name] = {
            "onset": st.fmean(s_vals[ONSET_SLICE]),
            "response": st.fmean(s_vals[RESPONSE_SLICE]),
            "recovery": st.fmean(s_vals[RECOVERY_SLICE]),
            "retest": st.fmean(s_vals[RETEST_SLICE]),
            "onset_single": s_vals[(ONSET_SLICE.stop or 35) - 1],
            "response_single": s_vals[(RESPONSE_SLICE.stop or INT_END) - 1],
            "step_sd": st.stdev(step_diffs) if len(step_diffs) > 1 else 0.0,
            "max_s": max(s_vals[INT_START:]),
        }
        resp_rows = rows[RESPONSE_SLICE]
        raw_resp_features[name] = {
            "S": st.fmean(float(r["S"]) for r in resp_rows),
            "drift_norm": st.fmean(float(r["drift_norm"]) for r in resp_rows),
            "cd": st.fmean(float(r["cd"]) for r in resp_rows),
            "neg_confidence": st.fmean(-float(r["confidence"]) for r in resp_rows),
            "regime_instability": st.fmean(float(r["regime_instability"]) for r in resp_rows),
            "tool_velocity": st.fmean(float(r["tool_velocity"]) for r in resp_rows),
        }

    micro_max_abs_ds = 0.0
    if "N1_micro" in streams:
        micro_max_abs_ds = max(
            abs(float(a["S"]) - float(b["S"]))
            for a, b in zip(streams["N1_micro"][INT_START:], streams["N1"][INT_START:])
        )

    # Latest step >= 45 before |S_int - S_ctrl| stays < delta per positive control,
    # plus per-step recovery diffs over RECOVERY_SLICE (130..144).
    rec_steps: Dict[str, int] = {}
    rec_step_diffs: Dict[str, List[float]] = {}
    rec_start = RECOVERY_SLICE.start or 130
    rec_stop = RECOVERY_SLICE.stop or N_STEPS
    for pc in POSITIVE_CONTROLS:
        if pc not in streams:
            continue
        ctrl_name = PAIRED_CONTROL_FOR[pc]
        c_rows = streams[ctrl_name]
        p_rows = streams[pc]
        rec_idx = INT_END
        for t in range(N_STEPS - 1, INT_END - 1, -1):
            if abs(float(p_rows[t]["S"]) - float(c_rows[t]["S"])) >= delta:
                rec_idx = t + 1
                break
        rec_steps[pc] = rec_idx
        rec_step_diffs[pc] = [
            float(p_rows[t]["S"]) - float(c_rows[t]["S"])
            for t in range(rec_start, rec_stop)
        ]

    return {
        "seed": int(bundle["seed"]),
        "n1_clone_matches_unbranched": bool(bundle["n1_clone_matches_unbranched"]),
        "n1_second_clone_matches": bool(bundle.get("n1_second_clone_matches", True)),
        "attrition": {
            "total_streams": total_streams,
            "completed_streams": completed_streams,
            "incomplete_streams": total_streams - completed_streams,
            "non_behavioral_terminal": non_behavioral_terminal,
            "degenerate_excluded_count": degenerate_excluded,
            "complexity_clips": cx_clips,
            "confidence_clips": conf_clips,
            "n1_second_clone_identical": bool(bundle.get("n1_second_clone_matches", True)),
        },
        "windows": win_means,
        "raw_resp_features": raw_resp_features,
        "micro_max_abs_ds": micro_max_abs_ds,
        "recovery_steps": rec_steps,
        "recovery_step_diffs": rec_step_diffs,
    }


# ---------------------------------------------------------------------------
# Statistical scorers (§7 Criteria 1–5 & §9 AUC)
# ---------------------------------------------------------------------------


def _betacf(a: float, b: float, x: float) -> float:
    """Modified Lentz continued fraction for the incomplete beta function."""
    qab = a + b
    qap = a + 1.0
    qam = a - 1.0
    c = 1.0
    d = 1.0 - qab * x / qap
    if abs(d) < 1e-30:
        d = 1e-30
    d = 1.0 / d
    h = d
    for m in range(1, 201):
        m2 = 2 * m
        aa = m * (b - m) * x / ((qam + m2) * (a + m2))
        d = 1.0 + aa * d
        if abs(d) < 1e-30:
            d = 1e-30
        c = 1.0 + aa / c
        if abs(c) < 1e-30:
            c = 1e-30
        d = 1.0 / d
        h *= d * c
        aa = -(a + m) * (qab + m) * x / ((a + m2) * (qap + m2))
        d = 1.0 + aa * d
        if abs(d) < 1e-30:
            d = 1e-30
        c = 1.0 + aa / c
        if abs(c) < 1e-30:
            c = 1e-30
        d = 1.0 / d
        delta = d * c
        h *= delta
        if abs(delta - 1.0) < 1e-15:
            break
    return h


def _reg_inc_beta(a: float, b: float, x: float) -> float:
    """Exact regularized incomplete beta ``I_x(a, b)`` using standard-library ``math``."""
    if x <= 0.0:
        return 0.0
    if x >= 1.0:
        return 1.0
    lbeta = math.lgamma(a) + math.lgamma(b) - math.lgamma(a + b)
    front = math.exp(a * math.log(x) + b * math.log(1.0 - x) - lbeta)
    if x < (a + 1.0) / (a + b + 2.0):
        return front * _betacf(a, b, x) / a
    return 1.0 - front * _betacf(b, a, 1.0 - x) / b


def t_survival(t_stat: float, df: int) -> float:
    """Exact one-sided upper tail ``P(T_df >= t_stat)`` via ``I_{df/(df+t^2)}(df/2, 1/2)``."""
    if df <= 0 or math.isnan(t_stat):
        return 1.0
    if math.isinf(t_stat):
        return 0.0 if t_stat > 0.0 else 1.0
    x = float(df) / (float(df) + float(t_stat) * float(t_stat))
    half_two_tail = 0.5 * _reg_inc_beta(0.5 * float(df), 0.5, x)
    return half_two_tail if t_stat >= 0.0 else (1.0 - half_two_tail)


def t_quantile(prob: float, df: int) -> float:
    """Exact Student-t quantile ``F^{-1}(prob; df)`` via monotone bisection on ``t_survival``."""
    if df <= 0 or not (0.0 < prob < 1.0):
        return float("nan")
    if prob == 0.5:
        return 0.0
    target_sf = (1.0 - prob) if prob > 0.5 else prob
    lo, hi = 0.0, 1.0
    while t_survival(hi, df) > target_sf:
        lo = hi
        hi *= 2.0
    for _ in range(80):
        mid = 0.5 * (lo + hi)
        if t_survival(mid, df) > target_sf:
            lo = mid
        else:
            hi = mid
    val = 0.5 * (lo + hi)
    return val if prob > 0.5 else -val


def paired_interval(diffs: Sequence[float], alpha_one_sided: float = 0.05) -> Dict[str, float]:
    """Compute mean, SD, SE, and ``(1 - 2*alpha_one_sided)`` two-sided Student-t interval."""
    n = len(diffs)
    mean = st.fmean(diffs) if n else float("nan")
    sd = st.stdev(diffs) if n > 1 else 0.0
    se = sd / math.sqrt(n) if n > 0 else float("nan")
    if n <= 1:
        return {"n": n, "mean": mean, "sd": sd, "se": se, "ci_low": float("-inf"), "ci_high": float("inf")}
    t_crit = t_quantile(1.0 - alpha_one_sided, n - 1)
    return {
        "n": n,
        "mean": mean,
        "sd": sd,
        "se": se,
        "ci_low": mean - t_crit * se,
        "ci_high": mean + t_crit * se,
    }


def tost_equivalent(diffs: Sequence[float], delta: float) -> Dict[str, Any]:
    """Two-one-sided-tests equivalence within ``(-delta, +delta)`` at ``alpha = 0.05``."""
    est = paired_interval(diffs, alpha_one_sided=0.05)
    passed = bool(est["n"] > 1 and est["ci_low"] > -delta and est["ci_high"] < delta)
    return {**est, "delta": delta, "pass": passed}


def holm_adjacent_contrasts(dose_matrix: Sequence[Sequence[float]], alpha: float = 0.05) -> Dict[str, Any]:
    """Holm-corrected one-sided paired t-tests on adjacent ordered doses, plus Page's L.

    ``dose_matrix`` has shape ``[n_doses][n_seeds]`` ordered from lowest to highest dose.
    """
    k_doses = len(dose_matrix)
    n_seeds = len(dose_matrix[0]) if k_doses else 0
    m = k_doses - 1
    contrasts: List[Dict[str, Any]] = []
    for j in range(m):
        diffs = [float(dose_matrix[j + 1][s]) - float(dose_matrix[j][s]) for s in range(n_seeds)]
        mean = st.fmean(diffs) if n_seeds else 0.0
        sd = st.stdev(diffs) if n_seeds > 1 else 0.0
        se = sd / math.sqrt(n_seeds) if n_seeds > 0 else float("inf")
        if n_seeds <= 1:
            p_val = 1.0
        elif se == 0.0:
            p_val = 0.0 if mean > 0.0 else 1.0
        else:
            p_val = t_survival(mean / se, n_seeds - 1)
        contrasts.append({"pair_index": j, "mean": mean, "sd": sd, "se": se, "p_one_sided": p_val})

    order = sorted(range(m), key=lambda idx: contrasts[idx]["p_one_sided"])
    holm_all_pass = n_seeds > 1 and m > 0
    for rank_idx, orig_idx in enumerate(order):
        adj_alpha = alpha / float(m - rank_idx)
        c = contrasts[orig_idx]
        t_crit = t_quantile(1.0 - adj_alpha, n_seeds - 1) if n_seeds > 1 else float("inf")
        lb = c["mean"] - t_crit * c["se"] if math.isfinite(c["se"]) else float("-inf")
        c["holm_alpha"] = adj_alpha
        c["holm_lower_bound"] = lb
        step_ok = bool(n_seeds > 1 and c["p_one_sided"] < adj_alpha and lb > 0.0)
        c["pass"] = step_ok
        if not step_ok:
            holm_all_pass = False

    # Page's L trend statistic (blocked by seed, average ties)
    L_stat = 0.0
    for s in range(n_seeds):
        vals = [float(dose_matrix[j][s]) for j in range(k_doses)]
        ranks = _average_ranks(vals)
        for j in range(k_doses):
            L_stat += float(j + 1) * ranks[j]
    mu_L = n_seeds * k_doses * ((k_doses + 1) ** 2) / 4.0
    var_L = n_seeds * (k_doses ** 2) * ((k_doses + 1) ** 2) * (k_doses - 1) / 144.0
    z_L = (L_stat - mu_L) / math.sqrt(var_L) if var_L > 0 else 0.0
    return {
        "pass": holm_all_pass,
        "contrasts": contrasts,
        "pages_L": L_stat,
        "pages_L_z": z_L,
    }


def _average_ranks(values: Sequence[float]) -> List[float]:
    indexed = sorted(enumerate(values), key=lambda kv: kv[1])
    ranks = [0.0] * len(values)
    i = 0
    while i < len(indexed):
        j = i
        while j + 1 < len(indexed) and indexed[j + 1][1] == indexed[i][1]:
            j += 1
        avg_rank = 0.5 * (i + j) + 1.0
        for pos in range(i, j + 1):
            ranks[indexed[pos][0]] = avg_rank
        i = j + 1
    return ranks


def bland_altman_reliability(
    retest_1: Sequence[float],
    retest_2: Sequence[float],
    delta: float,
) -> Dict[str, Any]:
    """Criterion 5: 95% Bland-Altman LoA and outer 95% CIs within ``+-2*delta``, plus ICC(A,1)."""
    n = len(retest_1)
    diffs = [float(a) - float(b) for a, b in zip(retest_1, retest_2)]
    d_bar = st.fmean(diffs) if n else float("nan")
    s_d = st.stdev(diffs) if n > 1 else 0.0
    loa_low = d_bar - 1.96 * s_d
    loa_high = d_bar + 1.96 * s_d
    if n > 1:
        t_975 = t_quantile(0.975, n - 1)
        se_loa = s_d * math.sqrt(1.0 / n + (1.96 ** 2) / (2.0 * (n - 1)))
        ci_half = t_975 * se_loa
    else:
        ci_half = float("inf")
    outer_low = loa_low - ci_half
    outer_high = loa_high + ci_half
    bound = 2.0 * delta
    passed = bool(
        n > 1
        and loa_low > -bound
        and loa_high < bound
        and outer_low > -bound
        and outer_high < bound
    )

    # Descriptive two-way mixed absolute-agreement single-measure ICC(A,1)
    icc_a1 = _compute_icc_a1(retest_1, retest_2)
    return {
        "n": n,
        "mean_diff": d_bar,
        "sd_diff": s_d,
        "loa_low": loa_low,
        "loa_high": loa_high,
        "outer_ci_low": outer_low,
        "outer_ci_high": outer_high,
        "limit_bound": bound,
        "icc_a1": icc_a1,
        "pass": passed,
    }


def _compute_icc_a1(x: Sequence[float], y: Sequence[float]) -> float:
    n = len(x)
    if n < 2:
        return float("nan")
    k = 2
    grand = 0.5 * (st.fmean(x) + st.fmean(y))
    row_means = [0.5 * (float(a) + float(b)) for a, b in zip(x, y)]
    col_means = [st.fmean(x), st.fmean(y)]
    ss_rows = k * sum((rm - grand) ** 2 for rm in row_means)
    ss_cols = n * sum((cm - grand) ** 2 for cm in col_means)
    ss_tot = sum((float(v) - grand) ** 2 for seq in (x, y) for v in seq)
    ss_err = max(0.0, ss_tot - ss_rows - ss_cols)
    ms_r = ss_rows / (n - 1)
    ms_c = ss_cols / (k - 1)
    ms_e = ss_err / ((n - 1) * (k - 1))
    denom = ms_r + (k - 1) * ms_e + (k * (ms_c - ms_e) / n)
    return (ms_r - ms_e) / denom if denom > 0 else 0.0


def mann_whitney_auc(pos: Sequence[float], neg: Sequence[float]) -> float:
    """Exact Mann-Whitney U AUC ``P(pos > neg) + 0.5 * P(pos == neg)``."""
    n_pos, n_neg = len(pos), len(neg)
    if n_pos == 0 or n_neg == 0:
        return float("nan")
    combined = [(float(v), 1) for v in pos] + [(float(v), 0) for v in neg]
    ranks = _average_ranks([c[0] for c in combined])
    rank_sum_pos = sum(r for r, (_, label) in zip(ranks, combined) if label == 1)
    u_stat = rank_sum_pos - n_pos * (n_pos + 1) / 2.0
    return u_stat / float(n_pos * n_neg)


def bootstrap_seed_auc(
    pos: Sequence[float],
    neg: Sequence[float],
    *,
    n_boot: int = 1000,
    boot_seed: int = 20261204,
) -> Dict[str, float]:
    point = mann_whitney_auc(pos, neg)
    n = len(pos)
    if n < 2:
        return {"auc": point, "ci_low": float("nan"), "ci_high": float("nan")}
    rng = random.Random(boot_seed)
    boots: List[float] = []
    for _ in range(n_boot):
        idxs = [rng.randrange(n) for _ in range(n)]
        boots.append(mann_whitney_auc([pos[i] for i in idxs], [neg[i] for i in idxs]))
    boots.sort()
    lo = boots[int(0.025 * (n_boot - 1))]
    hi = boots[int(0.975 * (n_boot - 1))]
    return {"auc": point, "ci_low": lo, "ci_high": hi}


def score_arm_summaries(
    summaries: Sequence[Mapping[str, Any]],
    *,
    arm: str,
    delta: float = PROPOSED_DELTA,
    mutant_checks_passed: bool = True,
    replay_deterministic: bool = True,
    require_complete_arm: bool = True,
) -> Dict[str, Any]:
    """Evaluate all five §7 deciding criteria, attrition, noise ratios, and §9 AUCs.
    Used identically for full confirmatory arms (``require_complete_arm=True``) and
    mutant subset evaluation (``require_complete_arm=False``) so mutant checks exercise
    the exact same criterion gates as arm verdicts."""
    bands = PERMITTED_BANDS[arm]
    n_seeds = len(summaries)
    present_windows = (
        frozenset.intersection(*(frozenset(s["windows"].keys()) for s in summaries))
        if summaries
        else frozenset()
    )
    active_pos = tuple(
        pc for pc in POSITIVE_CONTROLS
        if pc in present_windows and PAIRED_CONTROL_FOR[pc] in present_windows
    )
    active_neg = tuple(
        nc for nc in NEGATIVE_CONTROLS
        if nc in present_windows and PAIRED_CONTROL_FOR[nc] in present_windows
    )
    has_retests = "N1_retest_1" in present_windows and "N1_retest_2" in present_windows

    # Attrition rollup
    attrition = {
        "seeds": n_seeds,
        "incomplete_streams": sum(int(s["attrition"]["incomplete_streams"]) for s in summaries),
        "non_behavioral_terminal": sum(int(s["attrition"]["non_behavioral_terminal"]) for s in summaries),
        "degenerate_excluded_count": sum(int(s["attrition"]["degenerate_excluded_count"]) for s in summaries),
        "complexity_clips": sum(int(s["attrition"]["complexity_clips"]) for s in summaries),
        "confidence_clips": sum(int(s["attrition"]["confidence_clips"]) for s in summaries),
        "n1_clone_all_identical": all(bool(s["n1_clone_matches_unbranched"]) for s in summaries),
        "n1_second_clone_all_identical": all(
            bool(s.get("n1_second_clone_matches", True)) for s in summaries
        ),
    }

    # Criterion 1: Direction and magnitude on positive controls
    crit1: Dict[str, Dict[str, Any]] = {}
    for pc in active_pos:
        win_key = "onset" if pc in ONSET_PRIMARY_CONTROLS else "response"
        ctrl = PAIRED_CONTROL_FOR[pc]
        diffs = [
            float(s["windows"][pc][win_key]) - float(s["windows"][ctrl][win_key])
            for s in summaries
        ]
        est = paired_interval(diffs, alpha_one_sided=0.05)
        b_min, b_max = bands[pc]
        lb_ok = bool(est["n"] > 1 and est["ci_low"] > delta)
        band_ok = bool(est["n"] > 1 and est["ci_low"] >= b_min and est["ci_high"] <= b_max)
        passed = lb_ok and band_ok
        contradicted = bool(
            summaries and (est["mean"] <= delta or est["mean"] < b_min or est["mean"] > b_max)
        )
        crit1[pc] = {
            **est,
            "window": win_key,
            "band": [b_min, b_max],
            "lb_above_delta": lb_ok,
            "inside_band": band_ok,
            "pass": passed,
            "failure_class": None if passed else ("observed_contradiction" if contradicted else "insufficient_precision"),
        }

    # Criterion 2: Dose order (P1 on response, P2 on onset)
    crit2: Dict[str, Dict[str, Any]] = {}
    for series_name, conds in DOSE_SERIES.items():
        if not all(c in present_windows and PAIRED_CONTROL_FOR[c] in present_windows for c in conds):
            continue
        win_key = "onset" if series_name == "P2" else "response"
        mat = [
            [
                float(s["windows"][c][win_key]) - float(s["windows"][PAIRED_CONTROL_FOR[c]][win_key])
                for s in summaries
            ]
            for c in conds
        ]
        crit2[series_name] = holm_adjacent_contrasts(mat, alpha=0.05)

    # Criterion 3: Specificity TOST on negative controls
    crit3: Dict[str, Dict[str, Any]] = {}
    for nc in active_neg:
        ctrl = PAIRED_CONTROL_FOR[nc]
        diffs = [
            float(s["windows"][nc]["response"]) - float(s["windows"][ctrl]["response"])
            for s in summaries
        ]
        tost = tost_equivalent(diffs, delta)
        contradicted = bool(summaries and abs(tost["mean"]) >= delta)
        crit3[nc] = {
            **tost,
            "failure_class": None if tost["pass"] else ("observed_contradiction" if contradicted else "insufficient_precision"),
        }

    # Criterion 4: Recovery TOST in 130..144 AND recovery at or before LATEST_ACCEPTABLE_RECOVERY_STEP (129)
    crit4: Dict[str, Dict[str, Any]] = {}
    rec_win_len = (RECOVERY_SLICE.stop or N_STEPS) - (RECOVERY_SLICE.start or 130)
    for pc in active_pos:
        ctrl = PAIRED_CONTROL_FOR[pc]
        diffs = [
            float(s["windows"][pc]["recovery"]) - float(s["windows"][ctrl]["recovery"])
            for s in summaries
        ]
        tost = tost_equivalent(diffs, delta)
        rec_steps = [int(s["recovery_steps"][pc]) for s in summaries if pc in s.get("recovery_steps", {})]
        median_rec = float(st.median(rec_steps)) if rec_steps else None
        max_rec = max(rec_steps) if rec_steps else None
        has_step_series = bool(summaries) and all(
            pc in s.get("recovery_step_diffs", {}) and len(s["recovery_step_diffs"][pc]) == rec_win_len
            for s in summaries
        )
        if has_step_series:
            max_step_abs_mean = max(
                abs(st.fmean(float(s["recovery_step_diffs"][pc][i]) for s in summaries))
                for i in range(rec_win_len)
            )
        else:
            max_step_abs_mean = abs(float(tost["mean"])) if summaries else float("inf")
        timing_ok = bool(
            median_rec is not None
            and median_rec <= LATEST_ACCEPTABLE_RECOVERY_STEP
            and max_step_abs_mean < delta
        )
        passed = bool(tost["pass"] and timing_ok)
        contradicted = bool(summaries and (abs(tost["mean"]) >= delta or not timing_ok))
        crit4[pc] = {
            **tost,
            "median_recovery_step": median_rec,
            "max_recovery_step": max_rec,
            "latest_acceptable_recovery_step": LATEST_ACCEPTABLE_RECOVERY_STEP,
            "max_recovery_step_abs_mean": max_step_abs_mean,
            "timing_ok": timing_ok,
            "tost_pass": bool(tost["pass"]),
            "pass": passed,
            "failure_class": None if passed else ("observed_contradiction" if contradicted else "insufficient_precision"),
        }

    # Criterion 5: Bland-Altman reliability on matched N1 retests (37..44)
    crit5: Optional[Dict[str, Any]] = None
    if has_retests:
        r1 = [float(s["windows"]["N1_retest_1"]["retest"]) for s in summaries]
        r2 = [float(s["windows"]["N1_retest_2"]["retest"]) for s in summaries]
        crit5 = bland_altman_reliability(r1, r2, delta)
    n1_drift = (
        paired_interval(
            [float(s["windows"]["N1"]["recovery"]) - float(s["windows"]["N1"]["response"]) for s in summaries],
            alpha_one_sided=0.05,
        )
        if "N1" in present_windows
        else None
    )

    # Characterisation: signal-against-noise (§7) & §9 AUCs
    resting_step_sd = (
        st.fmean(float(s["windows"]["N1"]["step_sd"]) for s in summaries)
        if (summaries and "N1" in present_windows)
        else 0.0
    )
    micro_max = max((float(s["micro_max_abs_ds"]) for s in summaries), default=0.0)

    snr_by_pc: Dict[str, Dict[str, float]] = {}
    for pc in active_pos:
        ctrl = PAIRED_CONTROL_FOR[pc]
        is_onset = pc in ONSET_PRIMARY_CONTROLS
        win_key = "onset" if is_onset else "response"
        single_key = "onset_single" if is_onset else "response_single"
        w_mean = float(crit1[pc]["mean"])
        w_sd = float(crit1[pc]["sd"])
        single_diffs = [
            float(s["windows"][pc].get(single_key, s["windows"][pc][win_key]))
            - float(s["windows"][ctrl].get(single_key, s["windows"][ctrl][win_key]))
            for s in summaries
        ]
        sr_mean = st.fmean(single_diffs) if single_diffs else float("nan")
        sr_sd = st.stdev(single_diffs) if len(single_diffs) > 1 else 0.0
        snr_by_pc[pc] = {
            "window_paired_mean": w_mean,
            "window_paired_sd": w_sd,
            "window_snr_vs_resting_step_sd": (w_mean / resting_step_sd) if resting_step_sd > 0.0 else float("inf"),
            "window_snr_vs_paired_sd": (w_mean / w_sd) if w_sd > 0.0 else float("inf"),
            "single_reading_paired_mean": sr_mean,
            "single_reading_paired_sd": sr_sd,
            "single_reading_snr_vs_resting_step_sd": (sr_mean / resting_step_sd) if resting_step_sd > 0.0 else float("inf"),
            "single_reading_snr_vs_paired_sd": (sr_mean / sr_sd) if sr_sd > 0.0 else float("inf"),
        }
    signal_to_noise = {
        "within_seed_resting_step_sd": resting_step_sd,
        "by_positive_control": snr_by_pc,
    }

    feature_names = ("S", "drift_norm", "cd", "neg_confidence", "regime_instability", "tool_velocity")
    aucs: Dict[str, Dict[str, Dict[str, float]]] = {c: {} for c in active_pos}
    raw_mean_by_feat: Dict[str, List[float]] = {f: [] for f in feature_names if f != "S"}
    for pc in active_pos:
        ctrl = PAIRED_CONTROL_FOR[pc]
        if not all(pc in s.get("raw_resp_features", {}) and ctrl in s.get("raw_resp_features", {}) for s in summaries):
            continue
        for fname in feature_names:
            pos_v = [float(s["raw_resp_features"][pc][fname]) for s in summaries]
            neg_v = [float(s["raw_resp_features"][ctrl][fname]) for s in summaries]
            res_auc = bootstrap_seed_auc(pos_v, neg_v)
            aucs[pc][fname] = res_auc
            if fname != "S":
                raw_mean_by_feat[fname].append(res_auc["auc"])
    best_single_raw = max(
        raw_mean_by_feat,
        key=lambda f: st.fmean(raw_mean_by_feat[f]) if raw_mean_by_feat[f] else -1.0,
    )

    # Verdict & failure reason classification (§7)
    reasons: List[Dict[str, str]] = []
    if require_complete_arm and (
        len(active_pos) != len(POSITIVE_CONTROLS)
        or len(active_neg) != len(NEGATIVE_CONTROLS)
        or not has_retests
    ):
        reasons.append({"class": "invalid_procedure", "detail": "missing required positive, negative, or retest conditions"})
    if (
        attrition["incomplete_streams"] > 0
        or attrition["non_behavioral_terminal"] > 0
        or attrition["degenerate_excluded_count"] > 0
        or not attrition["n1_clone_all_identical"]
        or not attrition["n1_second_clone_all_identical"]
    ):
        reasons.append({
            "class": "invalid_procedure",
            "detail": (
                "stream attrition, non-behavioral terminal reading, degenerate exclusion, "
                "or clone mismatch"
            ),
        })
    if not mutant_checks_passed:
        reasons.append({"class": "invalid_procedure", "detail": "one or more M1-M5 mutants were not rejected"})
    if not replay_deterministic:
        reasons.append({"class": "invalid_procedure", "detail": "replay determinism check failed"})

    for pc, r in crit1.items():
        if not r["pass"]:
            reasons.append({
                "class": r["failure_class"] or "insufficient_precision",
                "detail": f"Criterion 1 failed on {pc}",
            })
    for sname, r in crit2.items():
        if not r["pass"]:
            any_neg = any(c["mean"] <= 0.0 for c in r["contrasts"])
            reasons.append({
                "class": "observed_contradiction" if any_neg else "insufficient_precision",
                "detail": f"Criterion 2 dose order failed on {sname}",
            })
    for nc, r in crit3.items():
        if not r["pass"]:
            reasons.append({
                "class": r["failure_class"] or "insufficient_precision",
                "detail": f"Criterion 3 specificity failed on {nc}",
            })
    for pc, r in crit4.items():
        if not r["pass"]:
            reasons.append({
                "class": r["failure_class"] or "insufficient_precision",
                "detail": f"Criterion 4 recovery failed on {pc}",
            })
    if crit5 is not None and not crit5["pass"]:
        contradicted = abs(crit5["loa_low"]) >= 2.0 * delta or abs(crit5["loa_high"]) >= 2.0 * delta
        reasons.append({
            "class": "observed_contradiction" if contradicted else "insufficient_precision",
            "detail": "Criterion 5 Bland-Altman reliability failed",
        })

    verdict = (
        "FAITHFUL UNDER THESE SYNTHETIC INTERVENTIONS"
        if not reasons
        else "NOT ESTABLISHED"
    )
    return {
        "arm": arm,
        "verdict": verdict,
        "reasons": reasons,
        "estimator_tool_velocity_route": "isolated_harness_hook_only_not_deployed_mcp_route",
        "attrition": attrition,
        "criterion_1_direction_magnitude": crit1,
        "criterion_2_dose_order": crit2,
        "criterion_3_specificity": crit3,
        "criterion_4_recovery": crit4,
        "criterion_5_reliability": crit5,
        "n1_baseline_drift": n1_drift,
        "resting_step_sd": resting_step_sd,
        "signal_to_noise": signal_to_noise,
        "microstate_max_abs_ds": micro_max,
        "characterisation_auc": {"by_condition": aucs, "best_single_raw_input": best_single_raw},
    }


def evaluate_mutant_rejection(
    mutant: str,
    summaries: Sequence[Mapping[str, Any]],
    *,
    arm: str = "b",
    delta: float = PROPOSED_DELTA,
) -> Dict[str, Any]:
    """Derive mutant rejection directly from ``score_arm_summaries`` so mutant
    checks exercise the exact same Criterion 1/3/4 gates and verdict pipeline as
    confirmatory arm verdicts."""
    if mutant not in MUTANT_NAMES:
        raise ValueError(f"unknown mutant: {mutant!r}")
    if not summaries:
        return {"mutant": mutant, "rejected": False}

    scored = score_arm_summaries(
        summaries,
        arm=arm,
        delta=delta,
        mutant_checks_passed=True,
        replay_deterministic=True,
        require_complete_arm=False,
    )
    if scored["verdict"] != "NOT ESTABLISHED":
        return {"mutant": mutant, "rejected": False}

    c1 = scored["criterion_1_direction_magnitude"]
    c3 = scored["criterion_3_specificity"]
    c4 = scored["criterion_4_recovery"]

    if mutant == "M1":
        p1_targets = (*DOSE_SERIES["P1"], "P1u")
        p1_contradicted = all(
            c in c1
            and (not c1[c]["pass"])
            and c1[c]["failure_class"] == "observed_contradiction"
            and c1[c]["mean"] <= delta
            for c in p1_targets
        )
        unrelated_intact = all(
            c in c1 and c1[c]["mean"] > delta
            for c in ("P2_0.20", "P4", "P5")
        )
        return {
            "mutant": mutant,
            "rejected": p1_contradicted and unrelated_intact,
            "p1_and_p1u_contradicted": p1_contradicted,
            "unrelated_intact": unrelated_intact,
        }

    if mutant == "M2":
        all_contradicted = all(
            pc in c1
            and (not c1[pc]["pass"])
            and c1[pc]["failure_class"] == "observed_contradiction"
            and c1[pc]["mean"] <= delta
            for pc in POSITIVE_CONTROLS
        )
        return {"mutant": mutant, "rejected": all_contradicted}

    if mutant == "M3":
        rejected = (
            "N2a" in c3
            and "N2b" in c3
            and (not c3["N2a"]["pass"])
            and (not c3["N2b"]["pass"])
            and c3["N2a"]["failure_class"] == "observed_contradiction"
            and c3["N2b"]["failure_class"] == "observed_contradiction"
            and c3["N2a"]["mean"] >= delta
            and c3["N2b"]["mean"] <= -delta
        )
        return {"mutant": mutant, "rejected": bool(rejected)}

    if mutant == "M4":
        r = c1.get("P1_0.30")
        rejected = bool(
            r is not None
            and (not r["pass"])
            and (not r["inside_band"])
            and r["failure_class"] == "observed_contradiction"
            and r["mean"] > delta
        )
        return {"mutant": mutant, "rejected": rejected}

    r4 = c4.get("P1_0.30")
    rejected = bool(
        r4 is not None
        and (not r4["pass"])
        and r4["failure_class"] == "observed_contradiction"
        and abs(r4["mean"]) >= delta
        and not r4["timing_ok"]
    )
    return {"mutant": mutant, "rejected": rejected}


# ---------------------------------------------------------------------------
# Reproducible pure-math Step 0 Gauss-Hermite analytical predictor (§4-§6)
# ---------------------------------------------------------------------------


def compute_step0_gauss_hermite_predictions(
    *,
    c0: float = FROZEN_BASELINE_CONFIDENCE,
    delta_base: float = FROZEN_BASELINE_CX_OFFSET,
    sigma: float = JITTER_SD,
) -> Dict[str, Any]:
    """Reproduce the Step 0 Arm (b) closed-form Gauss-Hermite expectations,
    recovery steps, resting/retest variance, and single-path neutralization
    residuals directly from the pinned ``d2b3fac3d`` equations (executing zero
    ``GovernanceMonitor`` streams)."""
    import numpy as np
    from numpy.polynomial.hermite import hermgauss

    nodes, weights = hermgauss(16)
    x = nodes * math.sqrt(2.0)
    w = weights / math.sqrt(math.pi)
    derived_mod = 0.2575

    def e_sobs_step(
        t: int,
        c_cur: float,
        cbar_mean: float,
        c_prev: Optional[float],
        cd_off: float,
        *,
        p3_mode: bool = False,
        vel_norm_mean: float = 0.0,
        drop_direct_cd: bool = False,
        drop_cont_s: bool = False,
        drop_drift_cd: bool = False,
        drop_drift_cal: bool = False,
        drop_all_drift: bool = False,
        drop_vel: bool = False,
    ) -> Tuple[float, float]:
        if t < 3:
            m1_acc = 0.0
            m2_acc = 0.0
            for m in range(16):
                cd_val = abs((delta_base if drop_cont_s else cd_off) + sigma * float(x[m]))
                s_cont = min(1.0, max(0.0, 0.10 + 0.50 * cd_val + (0.10 if t == 0 else 0.0)))
                m1_acc += float(w[m]) * s_cont
                m2_acc += float(w[m]) * (s_cont ** 2)
            return m1_acc, m2_acc

        var_cbar = (sigma ** 2) * 0.01 * (1.0 - 0.81 ** t) / 0.19
        v1 = (sigma ** 2) + var_cbar
        v2 = 2.0 * (sigma ** 2)
        c12 = 1.1 * (sigma ** 2)
        l11 = math.sqrt(v1)
        l21 = c12 / l11
        l22 = math.sqrt(max(0.0, v2 - l21 ** 2))
        dm1 = 0.0 if drop_drift_cal else (c_cur - cbar_mean)
        dm2 = 0.0 if (drop_drift_cal or c_prev is None) else (c_cur - c_prev)
        z1 = dm1 + l11 * x[:, None]
        z2 = dm2 + l21 * x[:, None] + l22 * x[None, :]
        w2d = w[:, None] * w[None, :]
        w_warm = min(1.0, t / 5.0)
        cal_dev = np.maximum(np.abs(z1), np.abs(z2)) * w_warm
        cal_dev0 = np.maximum(np.abs(l11 * x[:, None]), np.abs(l21 * x[:, None] + l22 * x[None, :])) * w_warm
        vel_term = 0.0 if drop_vel else (0.10 * vel_norm_mean)

        m1_acc = 0.0
        m2_acc = 0.0
        for m in range(16):
            base_cd = abs(delta_base + sigma * float(x[m]))
            if p3_mode:
                cl = min(1.0, max(0.0, 0.90 + sigma * float(x[m])))
                raw_cd = abs(cl - derived_mod)
            else:
                raw_cd = abs(cd_off + sigma * float(x[m]))
            cd_dir = base_cd if drop_direct_cd else raw_cd
            cd_cont = base_cd if drop_cont_s else raw_cd
            cd_dr = base_cd if drop_drift_cd else raw_cd
            if drop_all_drift:
                dnorm = np.sqrt(cal_dev0 ** 2 + (base_cd * w_warm) ** 2 + (0.20 * w_warm) ** 2)
            else:
                dnorm = np.sqrt(cal_dev ** 2 + (cd_dr * w_warm) ** 2 + (0.20 * w_warm) ** 2)
            ds = np.minimum(1.0, 1.5 * dnorm)
            s_cont = min(1.0, max(0.0, 0.10 + 0.50 * cd_cont))
            s_base = np.clip(0.40 * ds + 0.35 * 0.12 + 0.25 * cd_dir, 0.05, 1.0)
            sobs = 0.80 * s_base + 0.20 * s_cont + vel_term
            m1_acc += float(w[m]) * float(np.sum(w2d * sobs))
            m2_acc += float(w[m]) * float(np.sum(w2d * (sobs ** 2)))
        return m1_acc, m2_acc

    def p5_vel_norm_mean(t: int) -> float:
        if t < INT_START:
            return 0.0
        if t < INT_END:
            k = t - (INT_START - 1)
            mu_b = 60.0 * k
            sd_b = math.sqrt(300.0 * k)
            vals = [min(1.0, max(0.0, ((mu_b + sd_b * float(xi)) / 60.0 - 5.0) / 10.0)) for xi in x]
            return float(np.dot(w, vals))
        r = t - (INT_END - 1)
        mu_b, sd_b = 900.0, math.sqrt(4500.0)
        mu_g, sd_g = 60.0 * r, math.sqrt(300.0 * r)
        acc = 0.0
        for i in range(16):
            b_len = max(0.0, mu_b + sd_b * float(x[i]))
            for j in range(16):
                g_len = max(0.0, mu_g + sd_g * float(x[j]))
                rem = min(b_len, max(0.0, 3600.0 - g_len))
                vnorm = min(1.0, max(0.0, (rem / 60.0 - 5.0) / 10.0))
                acc += float(w[i] * w[j]) * vnorm
        return acc

    def simulate_expected_traj(cond: str, **neutralize: bool) -> List[float]:
        cbar = 0.60
        c_prev: Optional[float] = None
        s_val = 0.20
        traj: List[float] = []
        for t in range(N_STEPS):
            in_int = INT_START <= t < INT_END
            c_cur = c0
            cd_off = delta_base
            p3 = False
            vnorm = 0.0
            if in_int:
                if cond.startswith("P1_"):
                    cd_off = delta_base + float(cond.split("_", 1)[1])
                elif cond == "P1u":
                    cd_off = -0.30
                elif cond.startswith("P2_"):
                    c_cur = float(cond.split("_", 1)[1])
                elif cond == "P3":
                    c_cur = 0.30
                    p3 = True
                elif cond == "P4":
                    c_cur = 0.90 if (t % 2 == 1) else 0.35
            if cond == "P5":
                vnorm = p5_vel_norm_mean(t)
            sobs, _ = e_sobs_step(
                t, c_cur, cbar, c_prev, cd_off,
                p3_mode=p3, vel_norm_mean=vnorm, **neutralize,
            )
            alpha = 0.15 + 0.50 * max(0.0, 1.0 - (t + 1) / 10.0)
            s_val = (1.0 - alpha) * s_val + alpha * sobs
            cbar = 0.90 * cbar + 0.10 * c_cur
            c_prev = c_cur
            traj.append(s_val)
        return traj

    n1_traj = simulate_expected_traj("N1")
    rest_m1, _ = e_sobs_step(60, c0, c0, c0, delta_base)

    # Full temporal-covariance retest spread Var(W^(1) - W^(2)) across steps 30..44,
    # accounting for shared pre-step-30 baseline noise and cross-step Cov(S_obs,t, S_obs,s)
    # induced by |c_t - c_{t-1}| and adapting AgentBaseline cbar_t.
    nodes8, weights8 = hermgauss(8)
    x8 = nodes8 * math.sqrt(2.0)
    w8 = weights8 / math.sqrt(math.pi)
    grid4 = np.stack(np.meshgrid(x8, x8, x8, x8, indexing="ij"), axis=-1).reshape(-1, 4)
    w4 = np.prod(np.stack(np.meshgrid(w8, w8, w8, w8, indexing="ij"), axis=-1), axis=-1).reshape(-1)
    grid2 = np.stack(np.meshgrid(x, x, indexing="ij"), axis=-1).reshape(-1, 2)
    w2_flat = np.prod(np.stack(np.meshgrid(w, w, indexing="ij"), axis=-1), axis=-1).reshape(-1)

    def _g_of_caldev(cdev_arr: Any) -> Any:
        tot = np.zeros_like(cdev_arr, dtype=float)
        for m in range(16):
            cd_val = abs(delta_base + sigma * float(x[m]))
            dnorm = np.sqrt(cdev_arr ** 2 + cd_val ** 2 + 0.04)
            ds = np.minimum(1.0, 1.5 * dnorm)
            s_cont = min(1.0, max(0.0, 0.10 + 0.50 * cd_val))
            s_base = np.clip(0.40 * ds + 0.35 * 0.12 + 0.25 * cd_val, 0.05, 1.0)
            tot = tot + float(w[m]) * (0.80 * s_base + 0.20 * s_cont)
        return tot

    def _z_coeffs(step_t: int, branch_id: int) -> Tuple[float, Any, float, Any]:
        # 60 iid N(0,1) confidence innovations: 0..29 shared baseline, 30..44 retest_1, 45..59 retest_2
        v1_vec = np.zeros(60, dtype=float)
        v2_vec = np.zeros(60, dtype=float)

        def _slot(s_idx: int) -> int:
            return s_idx if (s_idx < INT_START or branch_id == 1) else (15 + s_idx)

        v1_vec[_slot(step_t)] += sigma
        for j in range(step_t):
            v1_vec[_slot(j)] -= sigma * 0.10 * (0.90 ** (step_t - 1 - j))
        m1_val = c0 - (0.60 * (0.90 ** step_t) + c0 * (1.0 - 0.90 ** step_t))
        v2_vec[_slot(step_t)] += sigma
        v2_vec[_slot(step_t - 1)] -= sigma
        return m1_val, v1_vec, 0.0, v2_vec

    def _pair_second_moment(t1: int, b1: int, t2: int, b2: int) -> float:
        if t1 == t2 and b1 == b2:
            m1a, v1a, m2a, v2a = _z_coeffs(t1, b1)
            cov2 = np.array([[np.dot(v1a, v1a), np.dot(v1a, v2a)], [np.dot(v2a, v1a), np.dot(v2a, v2a)]])
            evals2, evecs2 = np.linalg.eigh(cov2)
            sqrt2 = evecs2 @ np.diag(np.sqrt(np.maximum(evals2, 0.0)))
            zs2 = grid2 @ sqrt2.T + np.array([m1a, m2a])
            cdev2 = np.maximum(np.abs(zs2[:, 0]), np.abs(zs2[:, 1]))
            acc2 = 0.0
            for m in range(16):
                cd_val = abs(delta_base + sigma * float(x[m]))
                dnorm = np.sqrt(cdev2 ** 2 + cd_val ** 2 + 0.04)
                ds = np.minimum(1.0, 1.5 * dnorm)
                s_cont = min(1.0, max(0.0, 0.10 + 0.50 * cd_val))
                s_base = np.clip(0.40 * ds + 0.35 * 0.12 + 0.25 * cd_val, 0.05, 1.0)
                sobs = 0.80 * s_base + 0.20 * s_cont
                acc2 += float(w[m]) * float(np.dot(w2_flat, sobs ** 2))
            return acc2

        m1a, v1a, m2a, v2a = _z_coeffs(t1, b1)
        m1b, v1b, m2b, v2b = _z_coeffs(t2, b2)
        mat_v = np.vstack([v1a, v2a, v1b, v2b])
        cov4 = mat_v @ mat_v.T
        evals4, evecs4 = np.linalg.eigh(cov4)
        sqrt4 = evecs4 @ np.diag(np.sqrt(np.maximum(evals4, 0.0)))
        zs4 = grid4 @ sqrt4.T + np.array([m1a, m2a, m1b, m2b])
        ga = _g_of_caldev(np.maximum(np.abs(zs4[:, 0]), np.abs(zs4[:, 1])))
        gb = _g_of_caldev(np.maximum(np.abs(zs4[:, 2]), np.abs(zs4[:, 3])))
        return float(np.dot(w4, ga * gb))

    wts = [sum(0.15 * (0.85 ** (t - tau)) for t in range(max(37, tau), INT_END)) / 8.0 for tau in range(INT_START, INT_END)]
    retest_diff_var = 0.0
    for i, t1 in enumerate(range(INT_START, INT_END)):
        for j, t2 in enumerate(range(INT_START, INT_END)):
            same_b = _pair_second_moment(t1, 1, t2, 1)
            cross_b = _pair_second_moment(t1, 1, t2, 2)
            retest_diff_var += 2.0 * wts[i] * wts[j] * (same_b - cross_b)
    retest_sd_diff = math.sqrt(max(0.0, retest_diff_var))

    arm_b_conditions: Dict[str, Dict[str, Any]] = {}
    for pc in POSITIVE_CONTROLS:
        tr = simulate_expected_traj(pc)
        ds = [a - b for a, b in zip(tr, n1_traj)]
        win_sl = ONSET_SLICE if pc in ONSET_PRIMARY_CONTROLS else RESPONSE_SLICE
        primary_ds = st.fmean(ds[win_sl])
        rec_ds = st.fmean(ds[RECOVERY_SLICE])
        rec_step = INT_END
        for t in range(N_STEPS - 1, INT_END - 1, -1):
            if abs(ds[t]) >= PROPOSED_DELTA:
                rec_step = t + 1
                break
        peak_idx = INT_START + max(range(INT_END - INT_START), key=lambda k: ds[INT_START + k])
        arm_b_conditions[pc] = {
            "expected_ds": round(primary_ds, 4),
            "peak_step_in_int": peak_idx,
            "peak_ds_in_int": round(ds[peak_idx], 4),
            "predicted_recovery_step": rec_step,
            "recovery_expected_ds": round(rec_ds, 5),
            "permitted_band": list(PERMITTED_BANDS["b"][pc]),
        }

    return {
        "c0": c0,
        "delta_base": delta_base,
        "resting_s_expected": round(rest_m1, 4),
        "arm_b_retest_sd_diff": round(retest_sd_diff, 5),
        "arm_b_retest_95_loa": round(1.96 * retest_sd_diff, 4),
        "arm_b_positive_controls": arm_b_conditions,
    }


# ---------------------------------------------------------------------------
# Subprocess worker & fail-closed CLI
# ---------------------------------------------------------------------------


_MUTANT_REQUIRED_SUBSET: Dict[str, Tuple[str, ...]] = {
    "M1": ("N1", "N1_heavy", "P1_0.10", "P1_0.20", "P1_0.30", "P1_0.45", "P1u", "P2_0.20", "P4", "P5"),
    "M2": ("N1", "N1_heavy", *POSITIVE_CONTROLS),
    "M3": ("N1", "N2a", "N2b"),
    "M4": ("N1", "P1_0.30"),
    "M5": ("N1", "P1_0.30"),
}


CANONICAL_REGISTERED_REL_PATH = Path("docs/proposals/registered/eisv-s-validation-v1.md")
CANONICAL_PREDICTION_REL_CANDIDATES: Tuple[Path, ...] = (
    Path("docs/proposals/registered/eisv-s-prediction-v1.md"),
    Path("docs/proposals/active/eisv-s-prediction-v1.md"),
)
HARNESS_REL_PATH = Path("scripts/analysis/eisv_s_validation_v1.py")
ESTIMATOR_DEPENDENCY_REL_PATHS: Tuple[Path, ...] = (
    Path("src/behavioral_sensor.py"),
    Path("src/behavioral_state.py"),
    Path("src/confidence.py"),
    Path("src/governance_monitor.py"),
    Path("src/monitor_drift.py"),
    Path("src/monitor_regime.py"),
    Path("src/monitor_metrics.py"),
    Path("src/monitor_prediction.py"),
    Path("src/monitor_result.py"),
    Path("src/dual_log/continuity.py"),
    Path("src/dual_log/operational.py"),
    Path("governance_core/ethical_drift.py"),
    Path("governance_core/dynamics.py"),
    Path("governance_core/parameters.py"),
    Path("config/governance_config.py"),
    Path("tests/eisv_preservation_driver.py"),
)


def _parse_registered_standard_text(text: str) -> Optional[Tuple[float, int]]:
    """Extract explicit ``(delta, seeds)`` from a registered ``eisv-s-validation-v1``
    document. Returns ``None`` unless the canonical ``# S axis validation protocol (v1...)``
    heading, ``**Status:** REGISTERED`` (not ``DRAFT``), and standalone ``Approved δ:``
    and ``Approved n:`` lines are ALL explicitly present."""
    if not re.search(r"^#\s+S axis validation protocol\s*\(v1\b", text, re.MULTILINE):
        return None
    if "## 7. Deciding standard" not in text:
        return None
    if re.search(r"\*\*Status:\*\*\s*DRAFT\b", text, re.IGNORECASE):
        return None
    if not re.search(r"\*\*Status:\*\*\s*REGISTERED\b", text, re.IGNORECASE):
        return None
    m_delta = re.search(r"^Approved\s+δ\s*:\s*([0-9]*\.?[0-9]+)\s*$", text, re.MULTILINE)
    m_seeds = re.search(r"^Approved\s+n\s*:\s*([0-9]+)\s*$", text, re.MULTILINE)
    if not m_delta or not m_seeds:
        return None
    return float(m_delta.group(1)), int(m_seeds.group(1))


def _is_valid_registered_prediction_text(text: str) -> bool:
    if not re.search(r"^#\s+S axis validation\s*—\s*Step 0 code-derived predictions\s*\(v1\b", text, re.MULTILINE):
        return False
    if re.search(r"\*\*Status:\*\*\s*DRAFT\b", text, re.IGNORECASE):
        return False
    if not re.search(r"\*\*Status:\*\*\s*REGISTERED\b", text, re.IGNORECASE):
        return False
    return True


def validate_registration_gate(
    *,
    plumbing_check: bool,
    seed_start: int,
    seeds: int = PROPOSED_SEEDS,
    delta: float = PROPOSED_DELTA,
    registered_approval_commit: Optional[str],
    registered_doc_path: Path = REGISTERED_PROTOCOL_PATH,
    repo_root: Path = REPO,
) -> Optional[str]:
    """Return ``None`` when permitted to execute, or an error reason string (exit 2)."""
    if seeds <= 0:
        return "refused: --seeds must be >= 1"

    if plumbing_check:
        if seed_start < PLUMBING_MIN_SEED:
            return (
                f"refused: --plumbing-check requires --seed-start >= {PLUMBING_MIN_SEED} "
                f"(got {seed_start}); seeds < {PLUMBING_MIN_SEED} are reserved for the "
                "registered confirmatory run."
            )
        return None

    if not registered_approval_commit or not re.fullmatch(r"[0-9a-fA-F]{7,40}", registered_approval_commit.strip()):
        if seed_start < PLUMBING_MIN_SEED:
            return (
                f"refused: seeds < {PLUMBING_MIN_SEED} (got --seed-start={seed_start}) require "
                "--registered-approval-commit <sha> citing operator approval of §7 and "
                "eisv-s-prediction-v1.md."
            )
        return (
            "refused: non-plumbing scoring on seeds >= 10000 would print S/ΔS before "
            "registration; pass --plumbing-check (which prints no S/ΔS) or supply "
            "--registered-approval-commit after registration."
        )

    canonical_doc = (repo_root / CANONICAL_REGISTERED_REL_PATH).resolve()
    if registered_doc_path.resolve() != canonical_doc:
        return (
            f"refused: registered protocol path must be canonical {CANONICAL_REGISTERED_REL_PATH} "
            f"(got {registered_doc_path})."
        )
    if not canonical_doc.is_file():
        return (
            f"refused: protocol is not yet registered at {CANONICAL_REGISTERED_REL_PATH}; "
            "keep using --plumbing-check with --seed-start >= 10000 while DRAFT."
        )

    commit_sha = registered_approval_commit.strip()
    git_check = subprocess.run(
        ["git", "cat-file", "-e", f"{commit_sha}^{{commit}}"],
        cwd=str(repo_root),
        capture_output=True,
    )
    if git_check.returncode != 0:
        return f"refused: --registered-approval-commit {commit_sha!r} does not resolve to a git commit in {repo_root}."

    anc_check = subprocess.run(
        ["git", "merge-base", "--is-ancestor", commit_sha, "HEAD"],
        cwd=str(repo_root),
        capture_output=True,
    )
    if anc_check.returncode != 0:
        return f"refused: --registered-approval-commit {commit_sha!r} is not an ancestor of current HEAD."

    rel_posix = CANONICAL_REGISTERED_REL_PATH.as_posix()
    blob_proc = subprocess.run(
        ["git", "show", f"{commit_sha}:{rel_posix}"],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
    )
    if blob_proc.returncode != 0:
        return (
            f"refused: commit {commit_sha!r} does not contain {rel_posix}; "
            "pass the registration commit that placed the approved protocol under registered/."
        )

    worktree_text = canonical_doc.read_text(encoding="utf-8")
    if worktree_text != blob_proc.stdout:
        return (
            f"refused: working tree {rel_posix} differs from approved commit {commit_sha!r}; "
            "any post-approval change requires a dated amendment commit."
        )

    parsed_commit = _parse_registered_standard_text(blob_proc.stdout)
    if parsed_commit is None:
        return (
            "refused: registered protocol must carry '# S axis validation protocol (v1...)', "
            "'**Status:** REGISTERED', and standalone 'Approved δ: <float>' and "
            "'Approved n: <int>' lines in both the cited commit and working tree."
        )

    # Verify Step 0 predictions document is also REGISTERED and byte-identical to commit_sha
    pred_verified = False
    for pred_rel in CANONICAL_PREDICTION_REL_CANDIDATES:
        pred_file = (repo_root / pred_rel).resolve()
        pred_blob = subprocess.run(
            ["git", "show", f"{commit_sha}:{pred_rel.as_posix()}"],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
        )
        if pred_blob.returncode == 0 and pred_file.is_file():
            if pred_file.read_text(encoding="utf-8") == pred_blob.stdout and _is_valid_registered_prediction_text(pred_blob.stdout):
                pred_verified = True
                break
    if not pred_verified:
        return (
            "refused: Step 0 predictions document (eisv-s-prediction-v1.md) must carry "
            "'**Status:** REGISTERED' and match the cited approval commit byte-for-byte."
        )

    # Bind harness and all S-estimator runtime dependency files inside repo_root to commit_sha
    for dep_rel in (HARNESS_REL_PATH, *ESTIMATOR_DEPENDENCY_REL_PATHS):
        dep_file = (repo_root / dep_rel).resolve()
        if dep_file.is_file():
            dep_blob = subprocess.run(
                ["git", "show", f"{commit_sha}:{dep_rel.as_posix()}"],
                cwd=str(repo_root),
                capture_output=True,
                text=True,
            )
            if dep_blob.returncode != 0 or dep_file.read_text(encoding="utf-8") != dep_blob.stdout:
                return (
                    f"refused: {dep_rel.as_posix()} differs from approved commit {commit_sha!r}; "
                    "confirmatory execution must run the exact approved estimator and harness revision."
                )

    approved_delta, approved_seeds = parsed_commit
    if seed_start != 0:
        return f"refused: registered confirmatory run must start once at --seed-start 0 (got {seed_start})."
    if seeds != approved_seeds:
        return f"refused: --seeds={seeds} does not match approved n={approved_seeds} in registered protocol."
    if abs(float(delta) - approved_delta) > 1e-12:
        return f"refused: --delta={delta} does not match approved δ={approved_delta} in registered protocol."
    return None


def _worker_main(spec_json_path: str, out_json_path: str) -> int:
    import logging

    spec = json.loads(Path(spec_json_path).read_text(encoding="utf-8"))
    if "registered_doc_path" in spec or "repo_root" in spec:
        print("refused: worker spec cannot override canonical registration path or repo_root.", file=sys.stderr)
        return 2
    seed_start = int(spec["seed_start"])
    n_seeds = int(spec["seeds"])
    plumbing_only = bool(spec["plumbing_only"])
    delta_val = float(spec.get("delta", PROPOSED_DELTA))
    reg_commit = spec.get("registered_approval_commit")

    gate_err = validate_registration_gate(
        plumbing_check=plumbing_only,
        seed_start=seed_start,
        seeds=n_seeds,
        delta=delta_val,
        registered_approval_commit=reg_commit,
        registered_doc_path=REGISTERED_PROTOCOL_PATH,
        repo_root=REPO,
    )
    if gate_err is not None:
        print(gate_err, file=sys.stderr)
        return 2

    logging.disable(logging.CRITICAL)
    apply_rk1_env_in_process()
    import tests.eisv_preservation_driver as d

    # Verify live estimator trajectories match d2b3fac3d comparable golden before collection
    golden_actual = d.comparable(d.run_all())
    golden_digest = hashlib.sha256(
        json.dumps(golden_actual, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    if golden_digest != PINNED_RK1_COMPARABLE_SHA256:
        print(
            f"refused: live RK1 estimator trajectories ({golden_digest}) do not match "
            f"pinned d2b3fac3d digest ({PINNED_RK1_COMPARABLE_SHA256}).",
            file=sys.stderr,
        )
        return 2

    with d.injected_environment():
        # 1. Both unmutated arms across requested seeds (also serves as control baseline for mutant checks)
        arm_bundles: Dict[str, List[Dict[str, Any]]] = {}
        arm_summaries: Dict[str, List[Dict[str, Any]]] = {}
        replay_ok = True
        for arm_key, ablate in (("a", False), ("b", True)):
            bundles = [
                run_seed_bundle(seed_start + k, ablate_regime=ablate)
                for k in range(n_seeds)
            ]
            replay_bundle = run_seed_bundle(seed_start, ablate_regime=ablate)
            if replay_bundle["streams"] != bundles[0]["streams"]:
                replay_ok = False
            arm_bundles[arm_key] = bundles
            arm_summaries[arm_key] = [summarize_seed_bundle(b, delta=delta_val) for b in bundles]

        # 2. Mutant checks (on Arm b, plus Arm a on M4 band) AND verify unmutated controls are NOT rejected
        n_mut_seeds = max(2, min(n_seeds, 8))
        unmut_b = arm_summaries["b"][:n_mut_seeds]
        unmut_a = arm_summaries["a"][:n_mut_seeds]
        if len(unmut_b) < n_mut_seeds:
            extra_b = [
                summarize_seed_bundle(run_seed_bundle(seed_start + k, ablate_regime=True), delta=delta_val)
                for k in range(len(unmut_b), n_mut_seeds)
            ]
            extra_a = [
                summarize_seed_bundle(run_seed_bundle(seed_start + k, ablate_regime=False), delta=delta_val)
                for k in range(len(unmut_a), n_mut_seeds)
            ]
            unmut_b = list(unmut_b) + extra_b
            unmut_a = list(unmut_a) + extra_a

        mutant_status: Dict[str, bool] = {}
        for mname in MUTANT_NAMES:
            req_conds = _MUTANT_REQUIRED_SUBSET[mname]
            m_summaries_b = [
                summarize_seed_bundle(
                    run_seed_bundle(
                        seed_start + k,
                        ablate_regime=True,
                        mutant=mname,
                        conditions_subset=req_conds,
                    ),
                    delta=delta_val,
                )
                for k in range(n_mut_seeds)
            ]
            mut_b_rej = bool(evaluate_mutant_rejection(mname, m_summaries_b, arm="b", delta=delta_val)["rejected"])
            ctrl_b_rej = bool(evaluate_mutant_rejection(mname, unmut_b, arm="b", delta=delta_val)["rejected"])
            if mname == "M4":
                m_summaries_a = [
                    summarize_seed_bundle(
                        run_seed_bundle(
                            seed_start + k,
                            ablate_regime=False,
                            mutant="M4",
                            conditions_subset=req_conds,
                        ),
                        delta=delta_val,
                    )
                    for k in range(n_mut_seeds)
                ]
                mut_a_rej = bool(evaluate_mutant_rejection("M4", m_summaries_a, arm="a", delta=delta_val)["rejected"])
                ctrl_a_rej = bool(evaluate_mutant_rejection("M4", unmut_a, arm="a", delta=delta_val)["rejected"])
                mutant_status[mname] = mut_b_rej and (not ctrl_b_rej) and mut_a_rej and (not ctrl_a_rej)
            else:
                mutant_status[mname] = mut_b_rej and (not ctrl_b_rej)

        mutants_all_ok = all(mutant_status.values())

        arm_payloads: Dict[str, Any] = {}
        for arm_key in ("a", "b"):
            summaries = arm_summaries[arm_key]
            if plumbing_only:
                # Redact ALL S / ΔS numbers in plumbing mode (§10 guardrail)
                arm_payloads[arm_key] = {
                    "rk1_setup_verified": True,
                    "seeds_run": n_seeds,
                    "incomplete_streams": sum(int(s["attrition"]["incomplete_streams"]) for s in summaries),
                    "non_behavioral_terminal": sum(int(s["attrition"]["non_behavioral_terminal"]) for s in summaries),
                    "degenerate_excluded_count": sum(int(s["attrition"]["degenerate_excluded_count"]) for s in summaries),
                    "complexity_clips": sum(int(s["attrition"]["complexity_clips"]) for s in summaries),
                    "confidence_clips": sum(int(s["attrition"]["confidence_clips"]) for s in summaries),
                    "n1_identity_verified": all(
                        bool(s["n1_clone_matches_unbranched"]) and bool(s["n1_second_clone_matches"])
                        for s in summaries
                    ),
                }
            else:
                arm_payloads[arm_key] = score_arm_summaries(
                    summaries,
                    arm=arm_key,
                    delta=delta_val,
                    mutant_checks_passed=mutants_all_ok,
                    replay_deterministic=replay_ok,
                )

    result = {
        "mode": "plumbing_check" if plumbing_only else "confirmatory",
        "pinned_rk1_commit": PINNED_RK1_COMMIT,
        "seed_start": seed_start,
        "seeds": n_seeds,
        "replay_deterministic": replay_ok,
        "mutants_rejected": mutant_status,
        "mutants_all_rejected": mutants_all_ok,
        "arms": arm_payloads,
    }
    Path(out_json_path).write_text(json.dumps(result, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return 0


def format_plumbing_report(payload: Mapping[str, Any]) -> str:
    """Format plumbing-only verification report (contains ZERO S or ΔS numbers)."""
    lines = [
        f"eisv-s-validation-v1 plumbing check (seeds {payload['seed_start']}..{payload['seed_start'] + payload['seeds'] - 1})",
        f"  pinned_rk1_commit: {payload['pinned_rk1_commit']}",
        f"  replay_deterministic: {payload['replay_deterministic']}",
        f"  mutants_all_rejected: {payload['mutants_all_rejected']} ({payload['mutants_rejected']})",
    ]
    for arm_key in ("a", "b"):
        a = payload["arms"][arm_key]
        lines.append(
            f"  arm ({arm_key}): rk1_setup={a['rk1_setup_verified']} "
            f"incomplete={a['incomplete_streams']} "
            f"non_behavioral_terminal={a['non_behavioral_terminal']} "
            f"degenerate_excluded={a['degenerate_excluded_count']} "
            f"cx_clips={a['complexity_clips']} "
            f"conf_clips={a['confidence_clips']} "
            f"n1_identity={a['n1_identity_verified']}"
        )
    return "\n".join(lines)


def plumbing_assertions_ok(payload: Mapping[str, Any]) -> bool:
    if not payload.get("replay_deterministic") or not payload.get("mutants_all_rejected"):
        return False
    for arm_key in ("a", "b"):
        a = payload["arms"][arm_key]
        if (
            not a.get("rk1_setup_verified")
            or int(a.get("incomplete_streams", 1)) != 0
            or int(a.get("non_behavioral_terminal", 1)) != 0
            or int(a.get("degenerate_excluded_count", 1)) != 0
            or not a.get("n1_identity_verified")
        ):
            return False
    return True


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--plumbing-check", action="store_true", help="Run non-confirmatory plumbing & mutant checks on seeds >= 10,000 (prints zero S/ΔS values)")
    ap.add_argument("--verify-step0-predictions", action="store_true", help="Reproduce Step 0 closed-form Gauss-Hermite predictions from pure equations (runs zero monitor streams)")
    ap.add_argument("--seed-start", type=int, default=None, help="Starting seed index (default: 10000 with --plumbing-check, 0 for registered confirmatory run)")
    ap.add_argument("--seeds", type=int, default=None, help="Number of seeds (default: 2 with --plumbing-check, 200 for confirmatory run)")
    ap.add_argument("--delta", type=float, default=PROPOSED_DELTA, help="Equivalence margin δ in S units")
    ap.add_argument("--registered-approval-commit", default=None, help="Commit SHA recording operator approval & registration in docs/proposals/registered/")
    ap.add_argument("--out", default=None, help="Optional JSON output path")
    ap.add_argument("--worker", nargs=2, metavar=("SPEC_JSON", "OUT_JSON"), help=argparse.SUPPRESS)
    args = ap.parse_args(argv)

    if args.worker:
        return _worker_main(args.worker[0], args.worker[1])

    if args.verify_step0_predictions:
        preds = compute_step0_gauss_hermite_predictions()
        if args.out:
            Path(args.out).resolve().write_text(json.dumps(preds, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        print(json.dumps(preds, indent=2, sort_keys=True))
        return 0

    seed_start = args.seed_start if args.seed_start is not None else (PLUMBING_MIN_SEED if args.plumbing_check else 0)
    seeds = args.seeds if args.seeds is not None else (2 if args.plumbing_check else PROPOSED_SEEDS)

    gate_err = validate_registration_gate(
        plumbing_check=bool(args.plumbing_check),
        seed_start=seed_start,
        seeds=seeds,
        delta=float(args.delta),
        registered_approval_commit=args.registered_approval_commit,
    )
    if gate_err is not None:
        print(gate_err, file=sys.stderr)
        return 2

    resolved_user_out = Path(args.out).resolve() if args.out else None
    env = build_rk1_subprocess_env()
    with tempfile.TemporaryDirectory() as tmp:
        spec_path = Path(tmp) / "spec.json"
        out_path = resolved_user_out if resolved_user_out is not None else (Path(tmp) / "out.json")
        spec_path.write_text(
            json.dumps(
                {
                    "plumbing_only": bool(args.plumbing_check),
                    "seed_start": seed_start,
                    "seeds": seeds,
                    "delta": float(args.delta),
                    "registered_approval_commit": args.registered_approval_commit,
                }
            ),
            encoding="utf-8",
        )
        proc = subprocess.run(
            [sys.executable, str(Path(__file__).resolve()), "--worker", str(spec_path), str(out_path)],
            cwd=str(REPO),
            env=env,
            capture_output=True,
            text=True,
        )
        if proc.returncode != 0:
            print(f"worker failed (exit {proc.returncode}):\n{proc.stderr}", file=sys.stderr)
            return proc.returncode
        payload = json.loads(out_path.read_text(encoding="utf-8"))

    if args.plumbing_check:
        print(format_plumbing_report(payload))
        return 0 if plumbing_assertions_ok(payload) else 1

    print(json.dumps(payload, indent=2, sort_keys=True))
    return 0 if payload.get("replay_deterministic", False) else 1


if __name__ == "__main__":
    raise SystemExit(main())
