"""``key``: Section 4.8 traversal and Section 5 draft/check orchestration with stub CLIs."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from scripts.eval import run_cross_review_study as cli
from scripts.eval.cross_review_study import commands, lanes, screening
from scripts.eval.cross_review_study.core import PINS, artifact_id, key_call_id, load_json_file, parse_utc
from scripts.eval.cross_review_study.ledger import CallStore
from tests.helpers.cross_review_study import (
    FakeClock, SyntheticRepo, empty_archive, lane_configs, set_plan, study_config, utc, write_stub,
)

BASE = "".join(f"line_{i} = {i}\n" for i in range(1, 31))


def pairs_repo(path: Path, n: int, tag: str = PINS["openai"]) -> tuple[SyntheticRepo, list[tuple[int, int]]]:
    repo = SyntheticRepo(path)
    repo.commit({f"src/m{i}.py": BASE for i in range(n)}, "chore: base (#1)", when="2026-09-01T00:00:00+00:00")
    pairs = []
    for i in range(n):
        intro, fix = 100 + i, 500 + i
        changed = BASE.replace("line_5 = 5\n", f"line_5 = 5\nextra_{i} = {i}\nmore_{i} = {i}\n")
        repo.commit({f"src/m{i}.py": changed}, f"feat: m{i} [model:{tag}] (#{intro})\n\nbody\n",
                    when=f"2026-10-02T{i:02d}:00:00+00:00")
        repo.commit({f"src/m{i}.py": BASE}, f"fix: undo m{i} (#{fix})\n\nUndo extra.\n\nDefect-in: #{intro}\n",
                    when=f"2026-10-03T{i:02d}:00:00+00:00")
        pairs.append((intro, fix))
    return repo, pairs


class KeyEnv:
    def __init__(self, tmp_path, monkeypatch, repo) -> None:
        self.tmp = tmp_path
        self.repo = repo
        self.stub, self.plan = write_stub(tmp_path / "stub", monkeypatch=monkeypatch)
        self.config = tmp_path / "config.json"
        self.config.write_text(json.dumps(study_config(lane_configs(self.stub, tmp_path / "sandbox",
                                                                    tmp_path / "realhome"))))
        self.private = tmp_path / "private"
        self.clock = FakeClock(utc("2026-12-10T08:00Z"))
        # Replay the historical calendar with a synthetic amendment date for stub calls only.
        monkeypatch.setattr(commands, "APPROVAL_FLOOR", utc("2026-12-09T22:00Z"))
        monkeypatch.setenv("HOME", str(tmp_path / "runnerhome"))
        monkeypatch.setattr(screening, "SNAPSHOT", repo.head())
        monkeypatch.setattr(lanes.adapter("codex"), "admin_config_conflict", lambda paths=None: None)
        monkeypatch.setattr(lanes.adapter("antigravity"), "_auth_lock_path",
                            lambda: str(tmp_path / "agy-auth.lock"))
        archive = empty_archive(tmp_path / "archive")
        assert cli.main(["screen", "--repo", str(repo.path), "--pr-archive", str(archive), "--config",
                         str(self.config), "--private", str(self.private)], clock=self.clock) == 0

    def preflight(self) -> int:
        return cli.main(["preflight", "--config", str(self.config), "--private", str(self.private)],
                        clock=self.clock)

    def key(self) -> int:
        return cli.main(["key", "--private", str(self.private), "--config", str(self.config)], clock=self.clock)

    def cursor(self) -> dict:
        return load_json_file(self.private / "keys" / "cursor.json")


def test_key_refuses_before_preflight(tmp_path, monkeypatch, capsys):
    repo, _ = pairs_repo(tmp_path / "repo", 1)
    env = KeyEnv(tmp_path, monkeypatch, repo)
    assert env.key() == 1
    assert "run preflight first" in capsys.readouterr().err


def test_shared_pr_skip_and_tier_order(tmp_path, monkeypatch):
    repo = SyntheticRepo(tmp_path / "repo")
    repo.commit({"src/core.py": BASE}, "chore: base (#1)", when="2026-09-01T00:00:00+00:00")
    repo.commit({"src/core.py": BASE.replace("line_5 = 5\n", "line_5 = 5\nlinked = 1\n")},
                "feat: linked [model:gpt-6.2-sol] (#10)\n\nbody\n", when="2026-10-02T00:00:00+00:00")
    cur = (repo.path / "src/core.py").read_text()
    repo.commit({"src/core.py": cur.replace("line_20 = 20\n", "line_20 = 20\nblam_a = 1\nblam_b = 2\n")},
                "feat: dominant [model:gpt-6.2-sol] (#11)\n\nbody\n", when="2026-10-03T00:00:00+00:00")
    repo.commit({"src/core.py": BASE}, "fix: undo both (#12)\n\nRestores values.\n\nDefect-in: #10\n",
                when="2026-10-04T00:00:00+00:00")
    env = KeyEnv(tmp_path, monkeypatch, repo)
    assert env.preflight() == 0
    assert env.key() == 0
    steps = env.cursor()["steps"]
    assert [(s["artifact_id"], s.get("outcome"), s.get("accepted")) for s in steps] == [
        (artifact_id(10, 12), None, True), (artifact_id(11, 12), "skipped_shared_pr", None)]
    assert env.cursor()["accepted"]["openai"] == [artifact_id(10, 12)]


def test_draft_reject_skips_check_and_check_reject_excludes(tmp_path, monkeypatch):
    repo, pairs = pairs_repo(tmp_path / "repo", 2)
    env = KeyEnv(tmp_path, monkeypatch, repo)
    assert env.preflight() == 0
    set_plan(env.plan, {"openai": {"draft": ["reject", "ok"]}, "google": {"check": "reject"}})
    assert env.key() == 0
    cursor = env.cursor()
    assert cursor["accepted"]["openai"] == []
    first, second = cursor["steps"]
    assert first["reasons"] == ["draft:reject"] and first["check_call"] is None
    assert "checker rejected" in second["reasons"]
    store = CallStore(env.private / "keys")
    assert not store.started(key_call_id(first["artifact_id"], "check"))
    assert store.terminal(key_call_id(second["artifact_id"], "check"))["status"] == "valid"


def test_stratum_stops_after_four_accepts(tmp_path, monkeypatch):
    repo, pairs = pairs_repo(tmp_path / "repo", 5)
    env = KeyEnv(tmp_path, monkeypatch, repo)
    assert env.preflight() == 0
    assert env.key() == 0
    cursor = env.cursor()
    assert len(cursor["accepted"]["openai"]) == 4 and len(cursor["unused_tail"]["openai"]) == 1


def test_stratum_stops_after_ten_drafts(tmp_path, monkeypatch):
    repo, pairs = pairs_repo(tmp_path / "repo", 11)
    env = KeyEnv(tmp_path, monkeypatch, repo)
    assert env.preflight() == 0
    set_plan(env.plan, {"openai": {"draft": "reject"}})
    assert env.key() == 0
    cursor = env.cursor()
    assert len(cursor["steps"]) == 10 and len(cursor["unused_tail"]["openai"]) == 1


def test_key_time_limit_stops_globally(tmp_path, monkeypatch):
    repo, pairs = pairs_repo(tmp_path / "repo", 2)
    env = KeyEnv(tmp_path, monkeypatch, repo)
    assert env.preflight() == 0
    env.clock.current = utc("2026-12-10T17:30Z")
    assert env.key() == 0
    cursor = env.cursor()
    assert cursor["stopped"]["reason"] == "key_time_limit" and cursor["steps"] == []
    assert len(cursor["unused_tail"]["openai"]) == 2


def test_pending_check_at_freeze_completes_cursor_without_dispatch(tmp_path, monkeypatch):
    repo, _ = pairs_repo(tmp_path / "repo", 3)
    env = KeyEnv(tmp_path, monkeypatch, repo)
    assert env.preflight() == 0
    execute = commands.execute
    calls = []

    def cross_freeze(store, spec, *args, **kwargs):
        outcome = execute(store, spec, *args, **kwargs)
        calls.append(spec.family)
        if len(calls) == 3:
            env.clock.current = commands.FREEZE_TARGET
        return outcome

    monkeypatch.setattr(commands, "execute", cross_freeze)
    assert env.key() == 0
    cursor = env.cursor()
    first, missed = cursor["steps"]
    assert cursor["complete"] and cursor["stopped"]["reason"] == "key_time_limit"
    assert cursor["accepted"]["openai"] == [first["artifact_id"]]
    assert len(cursor["unused_tail"]["openai"]) == 1
    assert not missed["accepted"] and missed["check_call"] is None
    assert missed["reasons"] == ["check:freeze_target"]
    assert env.key() == 0 and env.cursor() == cursor
    assert calls == ["openai", "google", "openai"]


def readings_file(env, rows):
    path = env.private / "inputs" / "capacity-readings.jsonl"
    with open(path, "a") as fh:
        for row in rows:
            fh.write(json.dumps(row) + "\n")


def reading(family, time, value, usage=None, calls=None):
    return {"meter": f"{family}-meter", "family": family, "unit": "calls", "display_resolution": 1,
            "time": time, "reset_id": "r", "value": value, "binding": True, "exhausted": False,
            "interval_usage": usage, "study_calls_since_previous": calls}


def test_fresh_readings_gate_and_resume(tmp_path, monkeypatch):
    repo, pairs = pairs_repo(tmp_path / "repo", 2)
    env = KeyEnv(tmp_path, monkeypatch, repo)
    readings_file(env, [reading("openai", "2026-12-10T07:00:00Z", 60), reading("google", "2026-12-10T07:00:00Z", 60)])
    assert env.preflight() == 0
    assert env.key() == cli.EXIT_AWAITING_READINGS  # readings predate the canaries
    readings_file(env, [reading("openai", "2026-12-10T08:30:00Z", 58, "study_only", 2),
                        reading("google", "2026-12-10T08:30:00Z", 58, "study_only", 2)])
    env.clock.current = utc("2026-12-10T09:00Z")
    assert env.key() == cli.EXIT_AWAITING_READINGS  # one pair ran; the next needs fresh readings
    assert len(env.cursor()["steps"]) == 1
    readings_file(env, [reading("openai", "2026-12-10T09:30:00Z", 57, "study_only", 1),
                        reading("google", "2026-12-10T09:30:00Z", 57, "study_only", 1)])
    env.clock.current = utc("2026-12-10T10:00Z")
    assert env.key() == 0
    assert len(env.cursor()["accepted"]["openai"]) == 2


def test_interrupted_draft_requires_a_new_meter_reading(tmp_path, monkeypatch):
    repo, _ = pairs_repo(tmp_path / "repo", 2)
    env = KeyEnv(tmp_path, monkeypatch, repo)
    assert env.preflight() == 0
    readings_file(env, [reading("openai", "2026-12-10T08:30:00Z", 58)])
    env.clock.current = utc("2026-12-10T09:00Z")
    with monkeypatch.context() as patch:
        def interrupt(*args, **kwargs):
            raise KeyboardInterrupt

        patch.setattr(lanes, "run_process", interrupt)
        with pytest.raises(KeyboardInterrupt):
            env.key()
    readings_file(env, [reading("openai", "2026-12-10T09:05:00Z", 57, "study_only", 1)])
    env.clock.current = utc("2026-12-10T09:15Z")
    assert env.key() == cli.EXIT_AWAITING_READINGS
    interrupted, = CallStore(env.private / "keys").terminals()
    assert interrupted["status"] == "interrupted" and interrupted["end_utc"] is None
    readings_file(env, [reading("openai", "2026-12-10T09:30:00Z", 57, "study_only", 0)])
    env.clock.current = utc("2026-12-10T10:00Z")
    assert env.key() == 0


def test_key_reverification_checks_stored_checker_and_reports_witness_errors(tmp_path, monkeypatch):
    from scripts.eval.cross_review_study.core import StudyError, write_json_file

    repo, _ = pairs_repo(tmp_path / "repo", 1)
    env = KeyEnv(tmp_path, monkeypatch, repo)
    assert env.preflight() == 0
    assert env.key() == 0
    aid, = env.cursor()["accepted"]["openai"]
    matcher = commands.Matcher(load_json_file(env.private / "inputs/matcher-v0.json"))
    path = env.private / "keys" / f"{aid}.json"
    doc = load_json_file(path)
    commands._reverify_key(env.private, aid, matcher)
    for changed in ({"base": "altered"}, {commands.CHECK_BOOLEANS[0]: 1}):
        write_json_file(path, {**doc, "check": {**doc["check"], **changed}})
        with pytest.raises(StudyError, match="differs from its receipts"):
            commands._reverify_key(env.private, aid, matcher)
    write_json_file(path, doc)
    final = env.private / "keys" / key_call_id(aid, "check") / "final.bin"
    final.write_text(json.dumps({**doc["check"], "base": "O999999"}))
    with pytest.raises(StudyError, match="base witness cites no existing O reference"):
        commands._reverify_key(env.private, aid, matcher)


def test_capacity_reservation_stops_key_work(tmp_path, monkeypatch):
    repo, pairs = pairs_repo(tmp_path / "repo", 1)
    env = KeyEnv(tmp_path, monkeypatch, repo)
    assert env.preflight() == 0
    readings_file(env, [reading("google", "2099-01-01T00:00:00Z", 9)])
    assert env.key() == 0
    assert env.cursor()["stopped"]["reason"] == "capacity_reservation"


def test_auth_failure_on_a_key_lane_closes_the_family_and_stops_key_dispatch(tmp_path, monkeypatch, capsys):
    # Amendment 1, Section 5: record the candidate exclusion, close that family, stop all key
    # dispatch, persist the closure with its incident and the unused tails, and honor it on
    # restart; enroll then closes the cohort before scoring even with an accepted pair.
    repo, pairs = pairs_repo(tmp_path / "repo", 4)
    env = KeyEnv(tmp_path, monkeypatch, repo)
    assert env.preflight() == 0
    set_plan(env.plan, {"google": {"check": ["ok", "auth_failure"]}})
    assert env.key() == 0
    cursor = env.cursor()
    first, second = cursor["steps"]
    assert first["accepted"] is True and second["accepted"] is False
    assert second["reasons"] == ["check:auth_failure"]
    check_id = key_call_id(second["artifact_id"], "check")
    receipt = CallStore(env.private / "keys").terminal(check_id)
    assert (receipt["status"], receipt["class"]) == ("auth_failure", "infrastructure")
    assert receipt["incident"] == lanes_incident("google", check_id, "auth_failure")
    stopped = cursor["stopped"]
    assert {k: stopped[k] for k in ("reason", "family", "code", "call_id", "artifact_id", "incident")} == {
        "reason": "key_lane_closure", "family": "google", "code": "auth_failure", "call_id": check_id,
        "artifact_id": second["artifact_id"], "incident": receipt["incident"]}
    assert cursor["accepted"]["openai"] == [first["artifact_id"]]
    assert len(cursor["unused_tail"]["openai"]) == 2 and cursor["complete"] is True
    state = json.loads((env.tmp / "stub" / "state.json").read_text())
    assert env.key() == 0  # restart honors the closure
    assert json.loads((env.tmp / "stub" / "state.json").read_text()) == state  # no further key call
    assert env.cursor() == cursor
    monkeypatch.setattr(commands, "_git_head", lambda repo_: ("f" * 40, True))
    env.clock.current = utc("2026-12-10T18:00Z")
    out = tmp_path / "public"
    assert cli.main(["enroll", "--private", str(env.private), "--config", str(env.config), "--out", str(out)],
                    clock=env.clock) == 1
    assert "key lane closed on auth_failure" in capsys.readouterr().err
    closure = load_json_file(env.private / "inputs" / "closure.json")
    assert (closure["status"], closure["reason"], closure["family"], closure["incident"]) == (
        "closed_before_scoring", "key_lane_closure", "google", receipt["incident"])
    assert closure["accepted"]["openai"] == [first["artifact_id"]]
    assert not (out / "enrollment-v0.json").exists()


def test_pin_mismatch_on_a_key_check_invalidates_the_cohort_and_stops_key_dispatch(tmp_path, monkeypatch,
                                                                                  capsys):
    # Amendment 1, Section 3: key workers' served models are compared with the pin, and a
    # differing identifier takes the pin_mismatch integrity rule. Section 10: an integrity
    # breach "immediately invalidates the cohort regardless of rate. Stop new dispatch at the
    # first irreversible invalidation." Key dispatch stops at once (not exclude-and-continue),
    # the stop persists with its incident and unused tails, a restart honours it, and enroll
    # closes the invalid cohort before scoring.
    repo, pairs = pairs_repo(tmp_path / "repo", 4)
    env = KeyEnv(tmp_path, monkeypatch, repo)
    assert env.preflight() == 0
    set_plan(env.plan, {"google": {"check": ["ok", "dated_model"]}})
    assert env.key() == 0
    cursor = env.cursor()
    first, second = cursor["steps"]
    assert first["accepted"] is True and second["accepted"] is False
    assert second["reasons"] == ["check:pin_mismatch"]
    check_id = key_call_id(second["artifact_id"], "check")
    receipt = CallStore(env.private / "keys").terminal(check_id)
    assert (receipt["status"], receipt["class"], receipt["effective_model"]) == (
        "pin_mismatch", "integrity_breach", "gemini-4-neon-high-001")
    stopped = cursor["stopped"]
    assert {k: stopped[k] for k in ("status", "reason", "phase", "family", "code", "call_id", "artifact_id",
                                    "incident")} == {
        "status": "invalid", "reason": "integrity_breach", "phase": "key", "family": "google",
        "code": "pin_mismatch", "call_id": check_id, "artifact_id": second["artifact_id"],
        "incident": receipt["incident"]}
    assert len(cursor["unused_tail"]["openai"]) == 2 and cursor["complete"] is True
    state = json.loads((env.tmp / "stub" / "state.json").read_text())
    assert state.get("openai:draft") == 2 and state.get("google:check") == 2
    assert env.key() == 0  # restart honours the stop
    assert json.loads((env.tmp / "stub" / "state.json").read_text()) == state
    assert env.cursor() == cursor
    monkeypatch.setattr(commands, "_git_head", lambda repo_: ("f" * 40, True))
    env.clock.current = utc("2026-12-10T18:00Z")
    out = tmp_path / "public"
    capsys.readouterr()
    assert cli.main(["enroll", "--private", str(env.private), "--config", str(env.config), "--out", str(out)],
                    clock=env.clock) == 1
    assert "integrity breach pin_mismatch" in capsys.readouterr().err
    closure = load_json_file(env.private / "inputs" / "closure.json")
    assert (closure["status"], closure["reason"], closure["invalid"], closure["phase"], closure["family"],
            closure["incident"]) == ("closed_before_scoring", "integrity_breach", True, "key", "google",
                                     receipt["incident"])
    assert closure["accepted"]["openai"] == [first["artifact_id"]]
    assert not (out / "enrollment-v0.json").exists()


@pytest.mark.parametrize("captured", [True, False])
def test_interruption_preserves_key_invalidation(tmp_path, monkeypatch, captured):
    from scripts.eval.cross_review_study import ledger

    repo, _ = pairs_repo(tmp_path / "repo", 2)
    env = KeyEnv(tmp_path, monkeypatch, repo)
    assert env.preflight() == 0
    set_plan(env.plan, {"google": {"check": "dated_model"}})
    write = ledger.write_terminal

    def interrupt(store, receipt):
        if receipt["status"] == "pin_mismatch":
            if not captured:
                (store.call_dir(receipt["call_id"]) / "capture.json").unlink()
            raise KeyboardInterrupt
        write(store, receipt)

    with monkeypatch.context() as patch:
        patch.setattr(ledger, "write_terminal", interrupt)
        with pytest.raises(KeyboardInterrupt):
            env.key()
    assert env.key() == 0
    cursor = env.cursor()
    assert cursor["stopped"]["code"] == "pin_mismatch" and len(cursor["steps"]) == 1
    receipt = CallStore(env.private / "keys").terminal(cursor["stopped"]["call_id"])
    assert receipt["status"] == "interrupted"


def test_fresh_readings_use_each_meters_latest_reading(tmp_path, monkeypatch):
    # Section 3: "For each family, use the latest reading of each meter to determine whether
    # it is binding." A meter whose latest reading is nonbinding needs no fresh reading even
    # when an older reading of it was binding and predates the last call.
    repo, pairs = pairs_repo(tmp_path / "repo", 1)
    env = KeyEnv(tmp_path, monkeypatch, repo)
    assert env.preflight() == 0
    from scripts.eval.cross_review_study import capacity as cap

    ends = {r["family"]: r["end_utc"] for r in CallStore(env.private / "preflight").terminals()}
    rows = [dict(reading("google", "2026-12-10T07:00:00Z", 60), meter="g"),
            dict(reading("google", "2026-12-10T07:10:00Z", 59, "study_only", 0), meter="g", binding=False)]
    readings_file(env, rows)
    readings = cap.load_readings(env.private / "inputs" / "capacity-readings.jsonl")
    assert all(parse_utc(e) > utc("2026-12-10T07:10Z") for e in ends.values())
    assert commands._fresh_readings(env.private, readings) == []
    meter = cap.meters(readings)[0]
    assert meter.binding is False
    # The same meter with a binding latest reading that predates the canaries is stale.
    readings_file(env, [dict(reading("google", "2026-12-10T07:20:00Z", 58, "study_only", 0), meter="g")])
    readings = cap.load_readings(env.private / "inputs" / "capacity-readings.jsonl")
    assert commands._fresh_readings(env.private, readings) == ["g"]


def lanes_incident(family: str, call_id: str, code: str) -> str:
    from scripts.eval.cross_review_study.core import incident_id

    return incident_id(family, call_id, code)


def test_key_steps_record_the_reservation_calculation(tmp_path, monkeypatch):
    repo, pairs = pairs_repo(tmp_path / "repo", 1)
    env = KeyEnv(tmp_path, monkeypatch, repo)
    assert env.preflight() == 0
    assert env.key() == 0
    step = env.cursor()["steps"][0]
    assert step["reservation"]["ok"] and step["reservation"]["m"] == 3
    assert "meters" in step["reservation"]["calculation"]
    key_doc = load_json_file(env.private / "keys" / f"{step['artifact_id']}.json")
    assert [loc["id"] for loc in key_doc["locators"]] == [row["id"] for row in key_doc["card"]["evidence"]]
    assert all(loc["locator"] for loc in key_doc["locators"])
