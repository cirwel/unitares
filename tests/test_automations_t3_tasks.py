"""T3 Code scheduled tasks reach the automation census (read-only)."""

from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import sqlite3
import sys
from dataclasses import asdict
from pathlib import Path

import pytest

_MODULE_PATH = (
    Path(__file__).resolve().parent.parent / "scripts" / "ops" / "unitares-automations"
)
_loader = importlib.machinery.SourceFileLoader("unitares_automations_t3", str(_MODULE_PATH))
_spec = importlib.util.spec_from_loader(_loader.name, _loader)
assert _spec
census = importlib.util.module_from_spec(_spec)
sys.modules["unitares_automations_t3"] = census
_loader.exec_module(census)


def _create_t3_db(
    home: Path,
    *,
    projects: list[tuple] = (),
    tasks: list[tuple] = (),
    include_projects_table: bool = True,
) -> Path:
    db = home / ".t3/userdata/statev2.sqlite"
    db.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db)
    conn.execute(
        """CREATE TABLE scheduled_tasks (
             task_id TEXT PRIMARY KEY,
             title TEXT NOT NULL,
             prompt TEXT NOT NULL,
             enabled INTEGER NOT NULL,
             schedule_json TEXT NOT NULL,
             project_id TEXT NOT NULL,
             model_selection_json TEXT NOT NULL,
             next_run_at TEXT,
             last_run_at TEXT,
             last_run_status TEXT NOT NULL,
             last_run_error TEXT,
             run_count INTEGER NOT NULL,
             webhook_token TEXT,
             webhook_secret TEXT
           )"""
    )
    if include_projects_table:
        conn.execute(
            """CREATE TABLE projection_projects (
                 project_id TEXT PRIMARY KEY,
                 title TEXT NOT NULL,
                 workspace_root TEXT NOT NULL
               )"""
        )
        conn.executemany(
            "INSERT INTO projection_projects (project_id, title, workspace_root) VALUES (?, ?, ?)",
            projects,
        )
    conn.executemany(
        """INSERT INTO scheduled_tasks (
             task_id, title, prompt, enabled, schedule_json, project_id,
             model_selection_json, next_run_at, last_run_at, last_run_status,
             last_run_error, run_count, webhook_token, webhook_secret
           ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        tasks,
    )
    conn.commit()
    conn.close()
    return db


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setattr(census, "HOME", tmp_path)
    return tmp_path


class TestCollectT3ScheduledTasks:
    def test_collects_enabled_and_disabled_tasks_without_leaking_secrets(self, home):
        _create_t3_db(
            home,
            projects=[("proj-1", "unitares", str(home / "projects/unitares"))],
            tasks=[
                (
                    "scheduled-task:abc",
                    "UNITARES Release Readiness Brief",
                    "Fetch latest origin/master and run read-only release readiness check",
                    1,
                    json.dumps({"type": "fixed_time", "timeOfDay": "09:00", "weekdays": [1]}),
                    "proj-1",
                    json.dumps({"instanceId": "antigravity", "model": "gemini-4-neon"}),
                    "2027-01-04T16:00:00.000Z",
                    None,
                    "never",
                    None,
                    0,
                    "SUPER_SECRET_WEBHOOK_TOKEN",
                    "SUPER_SECRET_HMAC_KEY",
                ),
                (
                    "scheduled-task:def",
                    "Paused Webhook Watcher",
                    "Handle webhook",
                    0,
                    json.dumps({"type": "webhook"}),
                    "proj-1",
                    json.dumps({"instanceId": "codex", "model": "gpt-6.3-astra"}),
                    "2027-01-05T00:00:00.000Z",
                    "2026-12-28T10:00:00.000Z",
                    "failed",
                    "connection refused\ntraceback line 2",
                    3,
                    "ANOTHER_TOKEN",
                    "ANOTHER_SECRET",
                ),
            ],
        )

        warnings: list[str] = []
        items = census.collect_t3_scheduled_tasks(warnings)
        assert warnings == []
        assert len(items) == 2

        by_id = {item.id: item for item in items}
        brief = by_id["t3-code:scheduled-task:abc"]
        assert brief.source == "t3-code"
        assert brief.scheduler == "t3-scheduled-task"
        assert brief.runner == "antigravity"
        assert brief.kind == "release"
        assert brief.status == "active"
        assert brief.cadence == "Mon 09:00"
        assert brief.next_run == "2027-01-04T16:00:00.000Z"
        assert brief.last_status is None
        assert brief.command == []
        assert brief.workdir == str(home / "projects/unitares")
        assert "project=unitares" in brief.notes
        assert "model=gemini-4-neon" in brief.notes
        assert "runs=0" in brief.notes

        paused = by_id["t3-code:scheduled-task:def"]
        assert paused.status == "disabled"
        assert paused.cadence == "webhook"
        assert paused.next_run is None
        assert paused.last_status == "failed"
        assert paused.last_message == "connection refused"

        serialized = json.dumps([asdict(item) for item in items])
        for secret in (
            "SUPER_SECRET_WEBHOOK_TOKEN",
            "SUPER_SECRET_HMAC_KEY",
            "ANOTHER_TOKEN",
            "ANOTHER_SECRET",
        ):
            assert secret not in serialized

    @pytest.mark.parametrize(
        ("schedule", "expected"),
        [
            ({"type": "fixed_time", "timeOfDay": "09:00", "weekdays": [1, 4]}, "Mon,Thu 09:00"),
            ({"type": "fixed_time", "timeOfDay": "08:30"}, "daily 08:30"),
            ({"type": "interval", "everyMs": 3_600_000}, "every 1h"),
            ({"type": "interval", "everyMs": 900_000}, "every 15m"),
            ({"type": "interval", "everyMs": 90_000}, "every 90s"),
            ({"type": "once", "runAt": "2027-01-01T00:00:00Z"}, "once 2027-01-01T00:00:00Z"),
            ({"type": "webhook"}, "webhook"),
        ],
    )
    def test_schedule_formatting(self, schedule, expected):
        assert census._format_t3_schedule(json.dumps(schedule)) == expected

    @pytest.mark.parametrize(
        ("raw_status", "expected"),
        [
            ("never", None),
            ("succeeded", "ok"),
            ("completed", "ok"),
            ("failed", "failed"),
            ("running", "running"),
            ("queued", "running"),
        ],
    )
    def test_status_mapping(self, home, raw_status, expected):
        _create_t3_db(
            home,
            tasks=[
                (
                    "scheduled-task:s1",
                    "Status Probe",
                    "probe",
                    1,
                    json.dumps({"type": "interval", "everyMs": 300_000}),
                    "p1",
                    "{}",
                    None,
                    None,
                    raw_status,
                    None,
                    1,
                    None,
                    None,
                )
            ],
            include_projects_table=False,
        )
        items = census.collect_t3_scheduled_tasks([])
        assert len(items) == 1
        assert items[0].last_status == expected
        assert items[0].runner == "t3-code"

    def test_missing_db_degrades_quietly(self, home):
        warnings: list[str] = []
        assert census.collect_t3_scheduled_tasks(warnings) == []
        assert warnings == []

    def test_missing_table_degrades_quietly(self, home):
        db = home / ".t3/userdata/statev2.sqlite"
        db.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(db)
        conn.execute("CREATE TABLE other (id TEXT PRIMARY KEY)")
        conn.commit()
        conn.close()
        warnings: list[str] = []
        assert census.collect_t3_scheduled_tasks(warnings) == []
        assert warnings == []

    def test_corrupt_db_warns_without_raising(self, home):
        db = home / ".t3/userdata/statev2.sqlite"
        db.parent.mkdir(parents=True, exist_ok=True)
        db.write_text("not a sqlite file")
        warnings: list[str] = []
        assert census.collect_t3_scheduled_tasks(warnings) == []
        assert any("t3-code:" in w for w in warnings)

    def test_opens_read_only_and_leaves_db_writable(self, home):
        db = _create_t3_db(
            home,
            tasks=[
                (
                    "scheduled-task:ro",
                    "RO Check",
                    "check",
                    1,
                    json.dumps({"type": "webhook"}),
                    "p1",
                    "{}",
                    None,
                    None,
                    "succeeded",
                    None,
                    1,
                    None,
                    None,
                )
            ],
        )
        assert len(census.collect_t3_scheduled_tasks([])) == 1
        conn = sqlite3.connect(db)
        conn.execute("UPDATE scheduled_tasks SET run_count = 2 WHERE task_id = 'scheduled-task:ro'")
        conn.commit()
        conn.close()

    def test_print_table_includes_t3_code_in_default_highlights(self, capsys):
        report = {
            "tool_name": "unitares-automations",
            "tool_version": "0.1.1",
            "generated_at": "2026-12-30T00:00:00+00:00",
            "summary": {
                "total": 1,
                "by_source": {"t3-code": 1},
                "by_kind": {"release": 1},
                "warnings": [],
            },
            "automations": [
                {
                    "id": "t3-code:scheduled-task:abc",
                    "name": "UNITARES Release Readiness Brief",
                    "source": "t3-code",
                    "kind": "release",
                    "status": "active",
                    "last_status": None,
                    "cadence": "Mon 09:00",
                    "workdir": "/tmp/unitares",
                    "next_run": "2027-01-04T16:00:00.000Z",
                }
            ],
        }
        census.print_table(report, include_all=False)
        out = capsys.readouterr().out
        assert "[t3-code] UNITARES Release Readiness Brief" in out
        assert "omitted from default view" not in out
