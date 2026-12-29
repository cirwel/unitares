"""Operator selection of the check-in assessor (``UNITARES_CHECKIN_ASSESSOR``).

``eisv`` is the default and the behavior every deployment has run: each
accepted check-in claims an assessment and runs the EISV estimator
synchronously. ``none`` records the neutral checkpoint and returns a receipt
with no assessment, verdict, risk or policy action. Only the operator selects
it, through the server's environment; no request field or agent preference
can. Both the opt-in core Compose profile (``docker-compose.core.yml``) and
fresh ``uvx unitares`` local installs (``check_in_scores = false`` in
``settings.toml``) set ``none``. The bounded authorization is
``docs/proposals/active/eisv-core-boundary-v0.md`` section 13.2.

This module imports only ``os`` and the call-set declaration type, so server
startup, the MCP instructions builder and the background-task starter can
read it without loading the estimator.
"""

from __future__ import annotations

import os
from typing import Any, Mapping, Optional

from src.tool_call_sets import call_set

CHECKIN_ASSESSOR_ENV = "UNITARES_CHECKIN_ASSESSOR"
ASSESSOR_EISV = "eisv"
ASSESSOR_NONE = "none"
_ASSESSORS = (ASSESSOR_EISV, ASSESSOR_NONE)

# Error code a tool returns when it only reads or changes EISV state and the
# server runs without an assessor.
ASSESSOR_DISABLED_CODE = "ASSESSOR_DISABLED"

# What a no-assessor check-in adds to the agent's recent update history
# (recent_decisions), where an assessed check-in records its policy action.
# The decision-based loop rules count only pause/reject and proceed-family
# entries, so they pass over it; the timestamp rules still see the check-in.
CHECKIN_RECORDED = "recorded"

# Calls whose whole job is the estimator's state, thresholds or derived
# telemetry. With no assessor they answer ASSESSOR_DISABLED instead of
# creating a monitor and reporting its seed values. `config` is the router
# over get_thresholds/set_thresholds; `calibration` reports the trajectory
# health proxy the assessor's ground-truth collector feeds; export's
# `history` action (its default) exports the estimator's history, while
# `file` with complete_package=true keeps exporting the record. observe's
# agent, compare, similar and anomalies actions read and compare per-agent
# EISV state from monitors (anomalies are risk spikes and coherence drops);
# a no-assessor check-in still counts toward total_updates, so anomalies would
# analyze seed monitors. observe's aggregate action reads stored state rows,
# which this server never writes, so it reports nothing and stays available.
ASSESSOR_ONLY_CALLS = call_set(
    "assessor.only",
    tools={
        "simulate_update",
        "get_thresholds",
        "set_thresholds",
        "config",
        "cirs_protocol",
        "get_trajectory_status",
        "verify_trajectory_identity",
        "outcome_correlation",
        "calibration",
    },
    actions={
        ("export", "history"),
        ("observe", "agent"),
        ("observe", "compare"),
        ("observe", "similar"),
        ("observe", "anomalies"),
    },
)


# export(action='file') is assessor-only unless it asks for the complete
# package: without complete_package=true it exports the estimator's history.
# Kept apart from ASSESSOR_ONLY_CALLS because membership depends on an argument.
HISTORY_FILE_EXPORT = call_set(
    "assessor.history_file_export",
    actions={("export", "file")},
)


def _requests_complete_package(arguments: Optional[Mapping[str, Any]]) -> Optional[bool]:
    """The ``complete_package`` value as the export schema reads it.

    None when the value is one the schema would reject, so the handler's own
    validation answers it.
    """
    value = (arguments or {}).get("complete_package", False)
    try:
        from pydantic import TypeAdapter

        return TypeAdapter(bool).validate_python(value)
    except Exception:  # noqa: BLE001 - not a bool the schema accepts
        return None


def assessor_only_call(tool_name: str, arguments: Optional[Mapping[str, Any]] = None) -> bool:
    """Whether a call needs the assessor: an ASSESSOR_ONLY_CALLS member, or the
    history-only file export."""
    if ASSESSOR_ONLY_CALLS.matches(tool_name, arguments):
        return True
    return (
        HISTORY_FILE_EXPORT.matches(tool_name, arguments)
        and _requests_complete_package(arguments) is False
    )


class CheckinAssessorConfigError(ValueError):
    """UNITARES_CHECKIN_ASSESSOR holds a value the server cannot run with."""


def checkin_assessor() -> str:
    """Return the operator-selected check-in assessor, ``eisv`` or ``none``.

    Unset or blank selects ``eisv``. Case and surrounding whitespace are
    ignored, as for UNITARES_POLICY_ACTUATION. Any other value raises
    CheckinAssessorConfigError: an unknown value must not silently remove or
    keep the estimator. Server startup refuses such a value
    (``assessor_startup_refusal``), so a running server reads a valid one.
    """
    raw = os.getenv(CHECKIN_ASSESSOR_ENV, "eisv")
    value = (raw or "").strip().lower()
    if not value:
        return ASSESSOR_EISV
    if value not in _ASSESSORS:
        raise CheckinAssessorConfigError(
            f"{CHECKIN_ASSESSOR_ENV} must be 'eisv' or 'none'; got {raw!r}."
        )
    return value


def assessor_enabled() -> bool:
    """True unless the operator selected UNITARES_CHECKIN_ASSESSOR=none."""
    return checkin_assessor() == ASSESSOR_EISV


def require_observe_posture(posture: str) -> None:
    """Refuse the no-assessor path under the enforce posture.

    Enforce lets the estimator's recommendation pause an agent. With no
    assessor there is no recommendation, so running both would silently
    remove the circuit breaker the operator asked for.
    """
    if posture != "observe":
        raise CheckinAssessorConfigError(
            f"{CHECKIN_ASSESSOR_ENV}=none requires UNITARES_POLICY_ACTUATION=observe; "
            f"got {posture!r}. With no assessor there is no recommendation to enforce."
        )


def assessor_startup_refusal() -> Optional[str]:
    """The reason the server must not start with this configuration, or None.

    Two configurations are refused: a value other than ``eisv`` or ``none``,
    and ``none`` together with UNITARES_POLICY_ACTUATION=enforce. An invalid
    posture is left to its own reader, which fails every check-in.
    """
    try:
        assessor = checkin_assessor()
    except CheckinAssessorConfigError as exc:
        return f"Refusing to start: {exc}"
    if assessor == ASSESSOR_NONE:
        posture = os.getenv("UNITARES_POLICY_ACTUATION", "observe").strip().lower()
        if posture == "enforce":
            return (
                f"Refusing to start: {CHECKIN_ASSESSOR_ENV}=none cannot run with "
                "UNITARES_POLICY_ACTUATION=enforce. With no assessor there is no "
                "recommendation to enforce. Set UNITARES_POLICY_ACTUATION=observe, "
                f"or unset {CHECKIN_ASSESSOR_ENV} to run the EISV assessor."
            )
    return None


def assessor_disabled_message(tool_name: str) -> str:
    """Plain answer for a tool that needs the assessor on a server without one."""
    return (
        f"{tool_name} reads or changes EISV assessor state, and this server runs "
        f"without a check-in assessor ({CHECKIN_ASSESSOR_ENV}=none). Check-ins "
        "still record checkpoints; check_working_state reports the latest one, "
        "and record_result, request_review, the knowledge tools and export work."
    )
