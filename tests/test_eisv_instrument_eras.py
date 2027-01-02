"""EISV instrument eras and the per-row instrument stamp.

Covers the registry contract (config/eisv_instrument_eras.json), the
analysis-side window guard (src/eisv_eras.py), the row stamp and its
per-monitor check-in count (src/eisv_instrument.py), and the wiring that
persists both.
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from scripts.analysis import eisv_era_sql
from src import eisv_eras, eisv_instrument
from tests import eisv_preservation_driver as driver

REPO_ROOT = Path(__file__).resolve().parent.parent
UTC = timezone.utc


def _t(text: str) -> datetime:
    return datetime.fromisoformat(text).replace(tzinfo=UTC)


@pytest.fixture(autouse=True)
def _fresh_caches():
    eisv_instrument.reset_caches()
    yield
    eisv_instrument.reset_caches()


def _write_registry(tmp_path: Path, eras: list[dict]) -> Path:
    path = tmp_path / "eras.json"
    path.write_text(json.dumps({"schema": eisv_eras.REGISTRY_SCHEMA, "eras": eras}), encoding="utf-8")
    return path


def _entry(id_, at, kind="value", **extra):
    return {"id": id_, "kind": kind, "effective_at": at, "summary": id_, **extra}


# ---------------------------------------------------------------------------
# Registry contract
# ---------------------------------------------------------------------------


def test_registry_entries_are_well_formed_and_ordered():
    raw = json.loads(eisv_eras.REGISTRY_PATH.read_text(encoding="utf-8"))
    assert raw["schema"] == eisv_eras.REGISTRY_SCHEMA
    ids = [e["id"] for e in raw["eras"]]
    assert len(ids) == len(set(ids))
    for entry in raw["eras"]:
        assert entry["kind"] in eisv_eras.ENTRY_KINDS, entry["id"]
        assert entry.get("summary"), entry["id"]
        assert entry.get("refs"), entry["id"]
        if entry.get("effective_at") is not None:
            assert entry.get("effective_at_basis"), entry["id"]

    boundaries = eisv_eras.load_boundaries()
    timed = [b for b in boundaries if b.effective_at is not None]
    assert [b.effective_at for b in timed] == sorted(b.effective_at for b in timed)
    for b in timed:
        lo, hi = b.interval
        assert lo <= b.effective_at <= hi, b.id


def test_untimed_entries_only_after_every_timed_entry():
    """An entry without a time is a stamp-only boundary, so it must be newest."""
    boundaries = eisv_eras.load_boundaries()
    seen_untimed = False
    for b in boundaries:
        if b.effective_at is None:
            seen_untimed = True
        else:
            assert not seen_untimed, f"{b.id} is timed but follows an untimed entry"


def test_a_changed_golden_file_requires_a_new_era_entry():
    """Every change the golden trajectories pin must append a registry entry.

    The newest entry that records a golden hash must record the current one.
    A maths PR regenerates the golden file, so it has to add an entry with the
    new hash, and the stamp on every later row then names that era.
    """
    digest = hashlib.sha256(driver.GOLDEN_PATH.read_bytes()).hexdigest()
    pinned = [e for e in eisv_eras.load_registry()["eras"] if e.get("golden_sha256")]
    assert pinned, "no era entry records the golden trajectory hash"
    newest = pinned[-1]
    assert newest["golden_sha256"] == digest, (
        f"The golden trajectory file changed (sha256 {digest}) but the newest era "
        f"entry that records one is {newest['id']} ({newest['golden_sha256']}). Append "
        "an entry to config/eisv_instrument_eras.json for this instrument change, with "
        "golden_sha256 set to the new hash; effective_at may stay null until deployed."
    )
    assert newest["kind"] in eisv_eras.SPLITTING_KINDS
    assert eisv_eras.current_era_id() == newest["id"] or any(
        e["kind"] in eisv_eras.SPLITTING_KINDS
        for e in eisv_eras.load_registry()["eras"][
            eisv_eras.load_registry()["eras"].index(newest) + 1:
        ]
    )


def test_the_golden_guard_fires_on_an_unrecorded_change(monkeypatch, tmp_path):
    changed = tmp_path / "golden.json"
    changed.write_bytes(driver.GOLDEN_PATH.read_bytes() + b"\n")
    monkeypatch.setattr(driver, "GOLDEN_PATH", changed)
    with pytest.raises(AssertionError, match="Append an entry"):
        test_a_changed_golden_file_requires_a_new_era_entry()


def test_current_era_is_the_newest_splitting_entry(tmp_path):
    path = _write_registry(tmp_path, [
        _entry("X1", "2026-01-01T00:00:00Z"),
        _entry("X2", "2026-02-01T00:00:00Z"),
        _entry("C1", "2026-02-15T00:00:00Z", kind="population", config_hash="92a47c19ddf301d8"),
        _entry("L", "2026-03-01T00:00:00Z", kind="label_only"),
    ])
    assert eisv_eras.current_era_id(path) == "X2"
    assert eisv_eras.current_era_window_start(path) == (_t("2026-02-15"), None)


# ---------------------------------------------------------------------------
# Window guard
# ---------------------------------------------------------------------------


@pytest.fixture
def registry(tmp_path):
    return _write_registry(tmp_path, [
        _entry("X1", "2026-01-10T00:00:00Z"),
        _entry("L", "2026-01-15T00:00:00Z", kind="label_only"),
        _entry("X2", "2026-01-20T12:00:00Z", ambiguous_from="2026-01-20T11:00:00Z",
               ambiguous_until="2026-01-20T13:00:00Z"),
        _entry("P", "2026-01-25T00:00:00Z", kind="population"),
    ])


def test_window_inside_one_era_crosses_nothing(registry):
    assert eisv_eras.boundaries_crossed(_t("2026-01-11"), _t("2026-01-19"), path=registry) == []
    assert eisv_eras.require_single_era(_t("2026-01-11"), _t("2026-01-19"), path=registry) == []


def test_label_only_entries_do_not_split(registry):
    crossed = eisv_eras.boundaries_crossed(_t("2026-01-14"), _t("2026-01-16"), path=registry)
    assert crossed == []


def test_value_and_population_entries_split(registry):
    crossed = eisv_eras.boundaries_crossed(_t("2026-01-05"), _t("2026-01-30"), path=registry)
    assert [b.id for b in crossed] == ["X1", "X2", "P"]


def test_touching_the_ambiguous_interval_counts_as_crossing(registry):
    # Starts inside X2's interval: neither side of the change.
    assert [b.id for b in eisv_eras.boundaries_crossed(
        _t("2026-01-20T12:30"), _t("2026-01-21"), path=registry)] == ["X2"]
    # Starts once the interval has closed: wholly after.
    assert eisv_eras.boundaries_crossed(
        _t("2026-01-20T13:00"), _t("2026-01-21"), path=registry) == []
    # Ends where the interval opens: wholly before.
    assert eisv_eras.boundaries_crossed(
        _t("2026-01-19"), _t("2026-01-20T11:00"), path=registry) == []


def test_require_single_era_refuses_without_a_reason(registry):
    with pytest.raises(eisv_eras.EraCrossingError) as excinfo:
        eisv_eras.require_single_era(_t("2026-01-18"), _t("2026-01-22"), path=registry)
    assert [b.id for b in excinfo.value.crossed] == ["X2"]
    assert "era_windows" in str(excinfo.value)
    with pytest.raises(eisv_eras.EraCrossingError):
        eisv_eras.require_single_era(_t("2026-01-18"), _t("2026-01-22"), allow_cross="  ", path=registry)


def test_require_single_era_with_a_reason_still_reports_the_crossing(registry):
    crossed = eisv_eras.require_single_era(
        _t("2026-01-18"), _t("2026-01-22"), allow_cross="volume check only", path=registry)
    assert [b.id for b in crossed] == ["X2"]


def test_untimed_entry_splits_any_window_past_the_last_timed_one(tmp_path):
    path = _write_registry(tmp_path, [
        _entry("X1", "2026-01-10T00:00:00Z"),
        _entry("S1", None),
    ])
    assert [b.id for b in eisv_eras.boundaries_crossed(
        _t("2026-01-11"), _t("2026-01-12"), path=path)] == ["S1"]
    assert eisv_eras.boundaries_crossed(_t("2026-01-08"), _t("2026-01-09"), path=path) == []


def test_naive_bounds_are_rejected(registry):
    with pytest.raises(ValueError, match="timezone-aware"):
        eisv_eras.boundaries_crossed(datetime(2026, 1, 1), _t("2026-01-02"), path=registry)
    with pytest.raises(ValueError, match="after its start"):
        eisv_eras.boundaries_crossed(_t("2026-01-02"), _t("2026-01-01"), path=registry)


def test_era_windows_split_and_drop_ambiguous_intervals(registry):
    pieces = eisv_eras.era_windows(_t("2026-01-05"), _t("2026-01-30"), path=registry)
    assert pieces == [
        ("pre-E1", _t("2026-01-05"), _t("2026-01-10")),
        ("X1", _t("2026-01-10"), _t("2026-01-20T11:00")),
        ("X2", _t("2026-01-20T13:00"), _t("2026-01-25")),
        ("P", _t("2026-01-25"), _t("2026-01-30")),
    ]


def test_era_windows_inside_one_era(registry):
    assert eisv_eras.era_windows(_t("2026-01-11"), _t("2026-01-12"), path=registry) == [
        ("X1", _t("2026-01-11"), _t("2026-01-12")),
    ]


def test_check_window_returns_provenance_lines_inside_one_era(registry, capsys):
    lines = eisv_eras.check_window(_t("2026-01-11"), _t("2026-01-19"), path=registry)
    assert lines[0].startswith("EISV instrument window: 2026-01-11")
    assert lines[-1] == "Stamped instrument ids were not checked by this read."
    assert capsys.readouterr().err == ""


def test_check_window_refuses_a_crossing_and_prints_why(registry, capsys):
    assert eisv_eras.check_window(_t("2026-01-18"), _t("2026-01-22"), path=registry) is None
    err = capsys.readouterr().err
    assert err.startswith("refused:") and "X2" in err


def test_check_window_with_a_reason_names_the_pooled_changes(registry):
    lines = eisv_eras.check_window(
        _t("2026-01-18"), _t("2026-01-22"), allow_cross="volume only", path=registry)
    assert any("X2 (allowed: volume only)" in line for line in lines)


def test_check_window_refuses_mixed_stamped_ids(registry, capsys):
    counts = {None: 4, "X1:aaa": 3, "X1:bbb": 2}
    assert eisv_eras.check_window(
        _t("2026-01-11"), _t("2026-01-19"), id_counts=counts, path=registry) is None
    assert "2 different EISV instrument ids" in capsys.readouterr().err
    lines = eisv_eras.check_window(
        _t("2026-01-11"), _t("2026-01-19"), id_counts=counts, allow_cross="why", path=registry)
    assert "unstamped rows: 4." in lines[1]
    assert lines[2] == "**Pooled across stamped instrument ids** (allowed: why)."


def test_check_window_reports_a_single_stamped_id(registry):
    lines = eisv_eras.check_window(
        _t("2026-01-11"), _t("2026-01-19"), id_counts={"X1:aaa": 5}, path=registry)
    assert lines[1] == "Instrument ids: `X1:aaa` (5 rows); unstamped rows: 0."


def test_cross_era_argument_and_id_sql():
    import argparse

    parser = argparse.ArgumentParser()
    eisv_eras.add_cross_era_argument(parser)
    assert parser.parse_args(["--allow-cross-era", "why"]).allow_cross_era == "why"
    assert parser.parse_args([]).allow_cross_era is None
    sql = eisv_era_sql.instrument_id_counts_sql("%s", "%s")
    assert "recorded_at >= %s AND recorded_at < %s" in sql
    assert "synthetic = false" in sql
    assert "synthetic" not in eisv_era_sql.instrument_id_counts_sql("%s", "%s", include_synthetic=True)


def test_crossing_report_lists_changes_without_refusing(registry):
    report = eisv_eras.crossing_report(_t("2026-01-18"), _t("2026-01-22"), path=registry)
    assert report["schema"] == eisv_eras.CROSSING_REPORT_SCHEMA
    assert report["pooled_across_changes"] is True
    assert report["current_era"] == "P"
    assert [c["id"] for c in report["crossed"]] == ["X2"]
    assert report["crossed"][0]["effective_at"] == "2026-01-20T12:00:00+00:00"
    assert "X2" in eisv_eras.crossing_note(report)


def test_crossing_report_inside_one_era_is_quiet(registry):
    report = eisv_eras.crossing_report(_t("2026-01-11"), _t("2026-01-19"), path=registry)
    assert report["pooled_across_changes"] is False and report["crossed"] == []
    assert eisv_eras.crossing_note(report) == ""


def test_live_registry_splits_the_2026_10_15_changes():
    crossed = eisv_eras.boundaries_crossed(_t("2026-10-14"), _t("2026-10-16T02:00"))
    assert [b.id for b in crossed if b.effective_at is not None] == ["A1", "I1"]
    # The stop-rule T opens A1's ambiguous interval.
    a1 = next(b for b in crossed if b.id == "A1")
    assert a1.interval == (_t("2026-10-15T13:45"), _t("2026-10-15T14:14:53"))


def test_live_registry_times_rk1_from_its_deploy_restart():
    crossed = eisv_eras.boundaries_crossed(_t("2026-10-16T02:00"), _t("2026-10-17"))
    assert [b.id for b in crossed] == ["RK1"]
    assert crossed[0].interval == (_t("2026-10-16T02:59:50"), _t("2026-10-16T02:59:50"))


# ---------------------------------------------------------------------------
# Settling
# ---------------------------------------------------------------------------


def test_is_settled():
    assert eisv_eras.is_settled(None) is False
    assert eisv_eras.is_settled({"carried_from": None, "updates_since_change": 1}) is True
    assert eisv_eras.is_settled({"carried_from": "untracked", "updates_since_change": 49}) is False
    assert eisv_eras.is_settled({"carried_from": "A1:abc", "updates_since_change": 50}) is True
    assert eisv_eras.is_settled({"carried_from": "A1:abc", "updates_since_change": 5}, min_updates=5)


# ---------------------------------------------------------------------------
# Stamp and per-monitor track
# ---------------------------------------------------------------------------


def _monitor(update_count: int) -> SimpleNamespace:
    return SimpleNamespace(state=SimpleNamespace(update_count=update_count))


def test_stamp_is_absent_until_the_track_advances():
    assert eisv_instrument.stamp(_monitor(3)) is None


def test_a_new_monitor_starts_under_the_current_instrument():
    monitor = _monitor(1)
    eisv_instrument.advance(monitor)
    stamp = eisv_instrument.stamp(monitor)
    assert stamp["schema"] == eisv_instrument.STAMP_SCHEMA
    assert stamp["era"] == eisv_eras.current_era_id()
    assert stamp["id"] == f"{stamp['era']}:{stamp['config_hash']}"
    assert stamp["updates_since_change"] == 1
    assert stamp["carried_from"] is None
    assert stamp["build_sha"]


def test_a_monitor_with_prior_state_is_untracked_then_counts():
    monitor = _monitor(400)
    eisv_instrument.advance(monitor)
    eisv_instrument.advance(monitor)
    stamp = eisv_instrument.stamp(monitor)
    assert stamp["carried_from"] == eisv_instrument.UNTRACKED
    assert stamp["updates_since_change"] == 2


def test_an_instrument_change_restarts_the_count_and_names_the_predecessor():
    monitor = _monitor(400)
    setattr(monitor, eisv_instrument.TRACK_ATTR, {"id": "A1:0123456789abcdef", "updates": 900, "carried_from": None})
    eisv_instrument.advance(monitor)
    stamp = eisv_instrument.stamp(monitor)
    assert stamp["carried_from"] == "A1:0123456789abcdef"
    assert stamp["updates_since_change"] == 1


def test_same_instrument_keeps_counting():
    monitor = _monitor(400)
    eisv_instrument.advance(monitor)
    current = getattr(monitor, eisv_instrument.TRACK_ATTR)["id"]
    setattr(monitor, eisv_instrument.TRACK_ATTR, {"id": current, "updates": 70, "carried_from": "A1:x"})
    eisv_instrument.advance(monitor)
    assert eisv_instrument.stamp(monitor)["updates_since_change"] == 71
    assert eisv_instrument.stamp(monitor)["carried_from"] == "A1:x"


def test_a_threshold_override_changes_the_instrument_id():
    from src import runtime_config

    monitor = _monitor(1)
    eisv_instrument.advance(monitor)
    before = eisv_instrument.stamp(monitor)["id"]
    try:
        runtime_config.set_thresholds({"risk_approve_threshold": 0.31})
        eisv_instrument.advance(monitor)
        after = eisv_instrument.stamp(monitor)
    finally:
        runtime_config.clear_overrides()
    assert after["id"] != before
    assert after["carried_from"] == before
    assert after["updates_since_change"] == 1


@pytest.mark.parametrize("flag,value", [
    ("UNITARES_S_SETPOINT", "0"),
    ("UNITARES_PHI_TELEMETRY_ONLY", "0"),
    ("UNITARES_GROUNDING_APPLY", "1"),
    ("UNITARES_FLOOR_BREACH_CAUTION_APPLY", "1"),
    ("UNITARES_NEUTRALIZE_SENSOR_SELF_LOOPS", "0"),
    ("UNITARES_PER_AGENT_I_CALIBRATION", "0"),
    ("UNITARES_HOLD_UNREAD_AXES", "0"),
    ("UNITARES_SENSOR_DRIFT_AGENT_LOCAL", "0"),
    ("UNITARES_DROP_CONTINUITY_E_BLEND", "0"),
    ("UNITARES_DROP_UNIQUE_TOOLS_I_BLEND", "0"),
    ("UNITARES_ACTOR_WORK_TOOL_STATS", "0"),
    ("UNITARES_STATED_CONFIDENCE_ESTIMATOR_INERT", "0"),
    ("UNITARES_I_DYNAMICS", "logistic"),
    ("UNITARES_INTEGRATOR", "euler"),
    ("UNITARES_PARAMS_PROFILE", "v41"),
    ("UNITARES_PARAMS_JSON", '{"alpha": 0.5}'),
    ("UNITARES_SENSOR_COUPLING", "off"),
])
def test_value_affecting_flags_change_the_config_hash(monkeypatch, flag, value):
    monkeypatch.delenv(flag, raising=False)
    eisv_instrument.reset_caches()
    baseline = eisv_instrument.config_hash()
    monkeypatch.setenv(flag, value)
    eisv_instrument.reset_caches()
    assert eisv_instrument.config_hash() != baseline


def test_neutralize_sensor_self_loops_renormalization_splits_from_v1_boolean_hash(monkeypatch):
    """Upgrading UNITARES_NEUTRALIZE_SENSOR_SELF_LOOPS from #3185 (True) to #3197
    (renormalized_v2) changes the instrument id and resets settling on advance."""
    monkeypatch.setenv("UNITARES_NEUTRALIZE_SENSOR_SELF_LOOPS", "0")
    eisv_instrument.reset_caches()
    off_cfg = eisv_instrument.effective_config()
    assert "neutralize_sensor_self_loops" not in off_cfg
    off_hash = eisv_instrument.config_hash(off_cfg)

    v1_hash = eisv_instrument.config_hash({**off_cfg, "neutralize_sensor_self_loops": True})
    monkeypatch.delenv("UNITARES_NEUTRALIZE_SENSOR_SELF_LOOPS", raising=False)
    eisv_instrument.reset_caches()
    v2_cfg = eisv_instrument.effective_config()
    assert v2_cfg["neutralize_sensor_self_loops"] == "renormalized_v2"
    v2_hash = eisv_instrument.config_hash()
    assert len({off_hash, v1_hash, v2_hash}) == 3

    era = eisv_eras.current_era_id()
    v1_id = f"{era}:{v1_hash}"
    monitor = _monitor(120)
    setattr(
        monitor,
        eisv_instrument.TRACK_ATTR,
        {"id": v1_id, "updates": 80, "carried_from": None},
    )
    eisv_instrument.advance(monitor)
    stamp = eisv_instrument.stamp(monitor)
    assert stamp["id"] == f"{era}:{v2_hash}"
    assert stamp["carried_from"] == v1_id
    assert stamp["updates_since_change"] == 1
    assert eisv_eras.is_settled(stamp) is False


def test_class_calibration_tables_feed_the_config_hash(monkeypatch):
    from config import governance_config as gc

    baseline = eisv_instrument.config_hash()
    monkeypatch.setitem(gc.HEALTHY_OPERATING_POINT_BY_CLASS, "probe_class", (0.7, 0.8, 0.2))
    eisv_instrument.reset_caches()
    assert eisv_instrument.config_hash() != baseline


# Environment variables the EISV maths modules read, and how each is handled.
# A new UNITARES_* read in these files must be added to one of the two sets:
# COVERED when it can change persisted EISV values (and to _static_config),
# NOT_VALUE_AFFECTING otherwise, with the reason.
_MATHS_MODULES = (
    "governance_core",
    "config/governance_config.py",
    "src/behavioral_assessment.py",
    "src/behavioral_sensor.py",
    "src/behavioral_state.py",
    "src/governance_monitor.py",
    "src/confidence.py",
    "src/eisv_telemetry.py",
    "src/grounding",
)
_COVERED = {
    "UNITARES_S_SETPOINT", "UNITARES_PHI_TELEMETRY_ONLY", "UNITARES_GROUNDING_APPLY",
    "UNITARES_CLASS_CALIBRATION", "UNITARES_PARAMS_PROFILE", "UNITARES_PARAMS_JSON",
    "UNITARES_INTEGRATOR", "UNITARES_I_DYNAMICS", "UNITARES_SENSOR_COUPLING",
    "UNITARES_FLOOR_BREACH_CAUTION_APPLY", "UNITARES_NEUTRALIZE_SENSOR_SELF_LOOPS",
    "UNITARES_PER_AGENT_I_CALIBRATION", "UNITARES_HOLD_UNREAD_AXES",
    "UNITARES_SENSOR_DRIFT_AGENT_LOCAL", "UNITARES_DROP_CONTINUITY_E_BLEND",
    "UNITARES_DROP_UNIQUE_TOOLS_I_BLEND", "UNITARES_ACTOR_WORK_TOOL_STATS",
    "UNITARES_STATED_CONFIDENCE_ESTIMATOR_INERT",
    "UNITARES_BEHAVIORAL_SENSOR_REPAIR_V1",
}
_NOT_VALUE_AFFECTING = {
    "UNITARES_GROUNDING_SHADOW": "shadow record only",
    "UNITARES_FLOOR_BREACH_CAUTION_SHADOW": "shadow record only",
    "UNITARES_BASELINE_CACHE_MAXLEN": "cache size",
    "UNITARES_IDENTITY_STRICT": "who may write; recorded as a population era (ID)",
    "UNITARES_SESSION_MIRROR_APPLY": "session binding",
    "UNITARES_SESSION_MIRROR_SHADOW": "session binding",
    "UNITARES_PAUSE_AUTO_EXPIRE_SECONDS": "pause lifetime, not the estimate",
    "UNITARES_IPUA_PIN_CHECK": "identity binding",
    "UNITARES_PREFIX_BIND_FINGERPRINT": "identity binding",
    "UNITARES_SESSION_FINGERPRINT_CHECK": "identity binding",
}


def test_every_env_read_in_the_maths_modules_is_classified():
    pattern = re.compile(r"""(?:getenv|environ\.get|environ\[)\(?\s*["'](UNITARES_[A-Z0-9_]+)""")
    found = set()
    for rel in _MATHS_MODULES:
        root = REPO_ROOT / rel
        files = [root] if root.is_file() else sorted(root.rglob("*.py"))
        for path in files:
            found.update(pattern.findall(path.read_text(encoding="utf-8")))
    unclassified = found - _COVERED - set(_NOT_VALUE_AFFECTING)
    assert not unclassified, (
        f"{sorted(unclassified)} read in the EISV maths modules but not classified. If it "
        "can change persisted values, add it to src/eisv_instrument._static_config and "
        "_COVERED; otherwise add it to _NOT_VALUE_AFFECTING with the reason."
    )


def test_the_resident_roster_feeds_the_config_hash(monkeypatch):
    from src.grounding.class_indicator import RESIDENT_ROSTER_ENV

    monkeypatch.setenv(RESIDENT_ROSTER_ENV, "probe-a")
    eisv_instrument.reset_caches()
    first = eisv_instrument.config_hash()
    monkeypatch.setenv(RESIDENT_ROSTER_ENV, "probe-a,probe-b")
    eisv_instrument.reset_caches()
    assert eisv_instrument.config_hash() != first


def test_advance_is_fail_open(monkeypatch):
    def boom():
        raise RuntimeError("no config")

    monkeypatch.setattr(eisv_instrument, "config_hash", boom)
    monitor = _monitor(1)
    eisv_instrument.advance(monitor)
    assert eisv_instrument.stamp(monitor) is None


def test_hydration_starts_a_new_count():
    monitor = _monitor(50)
    eisv_instrument.mark_hydrated(monitor)
    assert eisv_instrument.stamp(monitor) is None
    eisv_instrument.advance(monitor)
    stamp = eisv_instrument.stamp(monitor)
    assert stamp["carried_from"] == eisv_instrument.HYDRATED
    assert stamp["updates_since_change"] == 1


@pytest.mark.parametrize("raw", [
    None,
    "I1:x",
    {"id": 3, "updates": 1, "carried_from": None},
    {"id": "I1:x", "updates": "1", "carried_from": None},
    {"id": "I1:x", "updates": 1, "carried_from": 5},
])
def test_restore_track_ignores_malformed_input(raw):
    monitor = _monitor(5)
    eisv_instrument.restore_track(monitor, raw)
    assert not hasattr(monitor, eisv_instrument.TRACK_ATTR)


def test_restore_track_round_trips_the_persisted_block():
    from src.agent_monitor_state import _attach_monitor_transients

    monitor = _monitor(10)
    eisv_instrument.advance(monitor)
    state_data: dict = {}
    _attach_monitor_transients(monitor, state_data)
    persisted = json.loads(json.dumps(state_data))[eisv_instrument.TRACK_STATE_KEY]

    restored = _monitor(10)
    eisv_instrument.restore_track(restored, persisted)
    assert eisv_instrument.stamp(restored) == eisv_instrument.stamp(monitor)


def test_the_monitor_loader_pops_the_track_before_state_parsing():
    source = (REPO_ROOT / "src" / "governance_monitor.py").read_text(encoding="utf-8")
    assert "restore_track(self, data.pop(TRACK_STATE_KEY, None))" in source
    assert "state_data[TRACK_STATE_KEY] = dict(instrument_track)" in source


# ---------------------------------------------------------------------------
# Persistence wiring
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_record_agent_state_persists_the_stamp():
    from src import agent_storage

    db = MagicMock()
    db.init = AsyncMock()
    db.get_identity = AsyncMock(return_value=SimpleNamespace(identity_id=7))
    db.record_agent_state = AsyncMock(return_value=1)
    stamp = {"schema": eisv_instrument.STAMP_SCHEMA, "era": "I1", "id": "I1:x"}
    agent_storage._db_ready_cache.clear()
    with patch("src.agent_storage.get_db", return_value=db):
        await agent_storage.record_agent_state(
            "agent-1", E=0.7, I=0.8, S=0.2, V=0.0, regime="EXPLORATION",
            coherence=0.5, eisv_instrument=stamp,
        )
        await agent_storage.record_agent_state(
            "agent-1", E=0.7, I=0.8, S=0.2, V=0.0, regime="EXPLORATION", coherence=0.5,
        )
    agent_storage._db_ready_cache.clear()
    first, second = (c.kwargs["state_json"] for c in db.record_agent_state.call_args_list)
    assert first["eisv_instrument"] == stamp
    assert "eisv_instrument" not in second


def test_the_live_update_path_advances_before_saving():
    source = (REPO_ROOT / "src" / "agent_loop_detection.py").read_text(encoding="utf-8")
    assert source.count("eisv_instrument.advance(monitor)") == 2
    for save in ("save_monitor_state(agent_id, monitor)", "await save_monitor_state_async(agent_id, monitor)"):
        index = source.index(save)
        assert "eisv_instrument.advance(monitor)" in source[index - 300:index], save


def test_both_record_sites_pass_the_stamp():
    source = (REPO_ROOT / "src" / "mcp_handlers" / "updates" / "phases.py").read_text(encoding="utf-8")
    # All three state-record sites in phases.py must pass the instrument stamp:
    # atomic checkpoint assessment commit, primary record_agent_state, and missing-agent recovery.
    assert source.count("eisv_instrument=_eisv_instrument_stamp(monitor)") == 3


# ---------------------------------------------------------------------------
# A reader wired to the guard
# ---------------------------------------------------------------------------


def test_basin_read_refuses_a_crossing_window(capsys):
    from scripts.analysis import basin_conjunct_binding_read as read

    assert read.main(["--window-days", "60"]) == 2
    assert "refused:" in capsys.readouterr().err


def test_current_era_window_start_for_the_live_registry():
    start, stamp_era = eisv_eras.current_era_window_start()
    current = next(b for b in reversed(eisv_eras.load_boundaries()) if b.splits)
    if current.interval is not None:
        assert (start, stamp_era) == (current.interval[1], None)
    else:
        assert stamp_era == eisv_eras.current_era_id()
    assert eisv_eras.boundaries_crossed(
        start, start + timedelta(days=1), stamp_filtered=stamp_era is not None) == []


def test_basin_read_default_start_matches_the_registry():
    from scripts.analysis import basin_conjunct_binding_read as read

    assert read.current_era_start() == eisv_eras.current_era_window_start()[0]


def test_current_era_window_start_timed_and_untimed(tmp_path):
    timed = _write_registry(tmp_path, [_entry("X1", "2026-01-10T00:00:00Z")])
    assert eisv_eras.current_era_window_start(timed) == (_t("2026-01-10"), None)
    untimed = tmp_path / "untimed.json"
    untimed.write_text(json.dumps({"schema": eisv_eras.REGISTRY_SCHEMA, "eras": [
        _entry("X1", "2026-01-10T00:00:00Z", ambiguous_until="2026-01-10T01:00:00Z"),
        _entry("S1", None),
    ]}), encoding="utf-8")
    assert eisv_eras.current_era_window_start(untimed) == (_t("2026-01-10T01:00"), "S1")
    assert eisv_eras.boundaries_crossed(
        _t("2026-01-11"), _t("2026-01-12"), stamp_filtered=True, path=untimed) == []
    with pytest.raises(eisv_eras.EraCrossingError):
        eisv_eras.require_single_era(_t("2026-01-11"), _t("2026-01-12"), path=untimed)


@pytest.mark.asyncio
async def test_basin_read_filters_on_the_stamp_for_an_untimed_era(monkeypatch, capsys):
    from scripts.analysis import basin_conjunct_binding_read as read

    calls = []

    class Conn(_FakeConn):
        async def fetch(self, query, *args):
            calls.append(args)
            return await super().fetch(query, *args)

    monkeypatch.setattr(read.asyncpg, "connect", AsyncMock(return_value=Conn([])))
    start = _t("2026-10-16T01:00")
    assert await read.run("db", start, start + timedelta(hours=1), stamp_era="S1") == 0
    assert calls and all(args[-1] == "S1" for args in calls)
    assert "era `S1` only" in capsys.readouterr().out


def test_require_single_instrument():
    assert eisv_eras.require_single_instrument({None: 40, "I1:a": 10}) == ["I1:a"]
    with pytest.raises(eisv_eras.EraCrossingError, match="2 different EISV instrument ids"):
        eisv_eras.require_single_instrument({"I1:a": 10, "I1:b": 3})
    assert eisv_eras.require_single_instrument(
        {"I1:a": 10, "I1:b": 3}, allow_cross="threshold A/B") == ["I1:a", "I1:b"]
    assert eisv_eras.require_single_instrument({"I1:a": 10, "I1:b": 0}) == ["I1:a"]


class _FakeConn:
    def __init__(self, id_rows):
        self.id_rows = id_rows
        self.queries = []

    async def fetch(self, query, *args):
        self.queries.append(query)
        return self.id_rows if "AS instrument_id" in query else []

    async def fetchrow(self, query, *args):
        return None

    async def close(self):
        pass


@pytest.mark.asyncio
async def test_basin_read_refuses_mixed_stamped_instruments(monkeypatch, capsys):
    from scripts.analysis import basin_conjunct_binding_read as read

    conn = _FakeConn([{"instrument_id": "I1:a", "n": 5}, {"instrument_id": "I1:b", "n": 2}])
    monkeypatch.setattr(read.asyncpg, "connect", AsyncMock(return_value=conn))
    start = _t("2026-10-16T01:00")
    assert await read.run("db", start, start + timedelta(hours=1)) == 2
    assert "2 different EISV instrument ids" in capsys.readouterr().err
    assert len(conn.queries) == 1

    conn = _FakeConn([{"instrument_id": "I1:a", "n": 5}, {"instrument_id": "I1:b", "n": 2}])
    monkeypatch.setattr(read.asyncpg, "connect", AsyncMock(return_value=conn))
    assert await read.run("db", start, start + timedelta(hours=1), allow_cross="A/B") == 0
    out = capsys.readouterr().out
    assert "Pooled across stamped instrument ids" in out and "`I1:b` (2 rows)" in out


def test_sn1_is_timed_and_post_deploy_window_is_single_era():
    sn1 = next(b for b in eisv_eras.load_boundaries() if b.id == "SN1")
    assert sn1.effective_at == _t("2026-11-05T22:56:34")
    assert eisv_eras.boundaries_crossed(_t("2026-11-06"), _t("2026-11-16"), stamp_filtered=True) == []
    assert eisv_eras.boundaries_crossed(_t("2026-11-06"), _t("2026-11-16")) == []
    assert "SN1" in [b.id for b in eisv_eras.boundaries_crossed(_t("2026-11-01"), _t("2026-11-10"))]
    assert eisv_eras.current_era_id() == "CI1"


def test_the_unflagged_input_gate_splits_the_rk1_window():
    """#3185's template-divergence exclusion had no flag, so the stamp stayed RK1.

    Only the time entry separates rows before and after it.
    """
    td1 = next(b for b in eisv_eras.load_boundaries() if b.id == "TD1")
    assert td1.splits and td1.config_hash is None
    assert td1.interval == (_t("2026-11-03T23:04:03"), _t("2026-11-03T23:06:24"))
    crossed = eisv_eras.boundaries_crossed(_t("2026-10-23"), _t("2026-11-05"))
    assert [b.id for b in crossed] == ["TD1"]
    assert eisv_eras.boundaries_crossed(_t("2026-10-23"), _t("2026-11-03T23:00")) == []
    assert eisv_eras.boundaries_crossed(_t("2026-11-03T23:07"), _t("2026-11-05T22:00")) == []
    # A stamp filter cannot see it: both sides carry the same instrument id.
    assert [b.id for b in eisv_eras.boundaries_crossed(
        _t("2026-10-23"), _t("2026-11-05"), stamp_filtered=True)] == ["TD1"]
    pieces = eisv_eras.era_windows(_t("2026-11-03T22:00"), _t("2026-11-04"))
    assert pieces == [
        ("RR1", _t("2026-11-03T22:00"), _t("2026-11-03T23:04:03")),
        ("TD1", _t("2026-11-03T23:06:24"), _t("2026-11-04")),
    ]
    assert eisv_eras.current_era_id() == "CI1"


def test_final_cutover_eras_are_timed_at_the_shared_restart():
    """HU1, SD1 and SH1 went live together at one governance-mcp restart."""
    restart = _t("2026-11-18T07:55:32")
    cutover = [b for b in eisv_eras.load_boundaries() if b.id in ("HU1", "SD1", "SH1")]
    assert [b.id for b in cutover] == ["HU1", "SD1", "SH1"]
    for b in cutover:
        assert b.effective_at == restart, b.id
        assert b.interval == (restart, _t("2026-11-18T08:11:03")), b.id
    crossed = eisv_eras.boundaries_crossed(_t("2026-11-17"), _t("2026-11-19"))
    # CI1 is registered without a time until it deploys, so a time window that
    # reaches past the cutover also reports it; only the timed ones are pinned.
    assert [b.id for b in crossed if b.effective_at is not None] == ["HU1", "SD1", "SH1"]
    pieces = eisv_eras.era_windows(_t("2026-11-18T07:00"), _t("2026-11-18T09:00"))
    assert pieces == [
        ("SN1", _t("2026-11-18T07:00"), restart),
        ("SH1", _t("2026-11-18T08:11:03"), _t("2026-11-18T09:00")),
    ]
    # While CI1 has no time, the current era starts at the last timed boundary
    # and readers select its rows by the stamp.
    assert eisv_eras.current_era_window_start() == (_t("2026-11-18T08:11:03"), "CI1")
