"""unitares_doctor's immortal_lease check: what it flags and what it must not.

The orphan it hunts is a local_beam lease whose plane-side holder keeps
auto-renewing after the client lost its lease_id. A remote_heartbeat lease has
no plane-side renew timer, only a TTL row the Reaper ends when the client stops
heartbeating, so it cannot be that orphan. Before this exclusion, Sentinel's
agent:/ presence lease (renewed by its client every ~300 s, never carrying a
substrate observation) warned on every doctor run.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT_DIR = REPO_ROOT / "scripts" / "dev"


@pytest.fixture(scope="module")
def doctor():
    sys.path.insert(0, str(SCRIPT_DIR))
    spec = importlib.util.spec_from_file_location(
        "unitares_doctor_immortal_test", SCRIPT_DIR / "unitares_doctor.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses resolve their module by name
    spec.loader.exec_module(module)
    return module


def _run(doctor, monkeypatch, row):
    seen: list[str] = []

    def fake_row(db_url, sql, timeout=20):
        seen.append(sql)
        return row

    monkeypatch.setattr(doctor, "_psql_row", fake_row)
    return doctor.check_immortal_lease("postgresql://unused"), seen[0]


def test_query_excludes_remote_heartbeat_holders(doctor, monkeypatch):
    _, sql = _run(doctor, monkeypatch, ["0", ""])
    assert "holder_kind IS DISTINCT FROM 'remote_heartbeat'" in sql
    # the original orphan discriminators stay in place
    assert "interval '35 minutes'" in sql
    assert "substrate_state_observed_at IS NULL" in sql


def test_reported_orphan_warns_with_the_surface(doctor, monkeypatch):
    result, _ = _run(doctor, monkeypatch, ["1", "resident:/sentinel_cycle"])
    assert result.status == doctor.Status.WARN
    assert "resident:/sentinel_cycle" in result.message


def test_no_rows_pass(doctor, monkeypatch):
    result, _ = _run(doctor, monkeypatch, ["0", ""])
    assert result.status == doctor.Status.PASS


def test_unqueryable_plane_skips(doctor, monkeypatch):
    result, _ = _run(doctor, monkeypatch, None)
    assert result.status == doctor.Status.SKIP
