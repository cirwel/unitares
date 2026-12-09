"""End-to-end fixture: every Section 12 command through the entry point, with stub CLIs only."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from scripts.eval import run_cross_review_study as cli
from scripts.eval.cross_review_study import commands, lanes, scoring, screening
from scripts.eval.cross_review_study.core import (
    PROTOCOL_RELPATH, StudyError, judge_id, load_json_file, load_jsonl_file, review_id,
)
from scripts.eval.cross_review_study.ledger import CallStore, ScoreLedger
from tests.helpers.cross_review_study import (
    FakeClock, empty_archive, lane_configs, set_plan, study_config, three_author_repo, utc, write_stub,
)

REPO = Path(__file__).resolve().parents[1]


class Study:
    def __init__(self, tmp_path: Path, monkeypatch) -> None:
        self.tmp = tmp_path
        self.repo, self.info = three_author_repo(tmp_path / "repo")
        self.archive = empty_archive(tmp_path / "archive")
        self.stub, self.plan = write_stub(tmp_path / "stub")
        self.config_doc = study_config(lane_configs(self.stub, tmp_path / "sandbox", tmp_path / "realhome"))
        self.config = tmp_path / "config.json"
        self.config.write_text(json.dumps(self.config_doc))
        self.private = tmp_path / "private"
        self.out = tmp_path / "public"
        self.clock = FakeClock(utc("2026-12-10T08:00Z"))
        monkeypatch.setenv("HOME", str(tmp_path / "runnerhome"))
        monkeypatch.setattr(screening, "SNAPSHOT", self.info["tip"])
        monkeypatch.setattr(commands, "_git_head", lambda repo: ("f" * 40, True))
        monkeypatch.setattr(lanes.adapter("codex"), "admin_config_conflict", lambda paths=None: None)
        monkeypatch.setattr(lanes.adapter("antigravity"), "_auth_lock_path",
                            lambda: str(tmp_path / "agy-auth.lock"))

    def main(self, *args: str) -> int:
        return cli.main(list(args), clock=self.clock)

    def prepare(self) -> None:
        assert self.main("screen", "--repo", str(self.repo.path), "--pr-archive", str(self.archive),
                         "--config", str(self.config), "--private", str(self.private)) == 0
        assert self.main("preflight", "--config", str(self.config), "--private", str(self.private)) == 0
        self.clock.current = utc("2026-12-10T09:00Z")
        assert self.main("key", "--private", str(self.private), "--config", str(self.config)) == 0
        self.clock.current = utc("2026-12-10T18:00Z")
        assert self.main("enroll", "--private", str(self.private), "--config", str(self.config),
                         "--out", str(self.out)) == 0
        assert self.main("verify", "--enrollment", str(self.enrollment), "--private", str(self.private)) == 0
        self.clock.current = utc("2026-12-11T10:00Z")

    @property
    def enrollment(self) -> Path:
        return self.out / "enrollment-v0.json"

    def run(self, *extra: str) -> int:
        return self.main("run", "--enrollment", str(self.enrollment), "--private", str(self.private), *extra)

    def report(self) -> int:
        return self.main("report", "--enrollment", str(self.enrollment), "--private", str(self.private),
                         "--out", str(self.out))

    def result(self) -> dict:
        return load_json_file(self.out / "result-v0.json")


@pytest.fixture
def study(tmp_path, monkeypatch):
    return Study(tmp_path, monkeypatch)


def test_failed_capture_canary_closes_lane_before_enrollment(study):
    set_plan(study.plan, {"anthropic": {"review": "invalid"}})
    assert study.main("screen", "--repo", str(study.repo.path), "--pr-archive", str(study.archive),
                      "--config", str(study.config), "--private", str(study.private)) == 0
    assert study.main("preflight", "--config", str(study.config), "--private", str(study.private)) == 0
    record = load_json_file(study.private / "preflight" / "capability-anthropic.json")
    assert record["lane"] == "closed" and record["reason"] == "capture:schema_invalid"
    study.clock.current = utc("2026-12-10T18:00Z")
    assert study.main("enroll", "--private", str(study.private), "--config", str(study.config),
                      "--out", str(study.out)) == 1


def test_full_study_happy_path(study, capsys):
    study.prepare()
    enrollment = load_json_file(study.enrollment)
    assert enrollment["limits"]["m"] == 3 and len(enrollment["artifacts"]) == 3
    assert enrollment["clean"] and enrollment["no_scored_output_seen"]
    assert (study.out / "enrollment-v0.json.sha256").read_text().endswith("  enrollment-v0.json\n")
    preflight = {f: load_json_file(study.private / "preflight" / f"capability-{f}.json")
                 for f in ("anthropic", "google", "openai")}
    assert all(r["lane"] == "open" for r in preflight.values())
    assert preflight["openai"]["canaries"]["capture"]["provenance_class"] == "requested_only"
    assert study.run() == 0
    assert study.run() == 1  # an unresumed second run refuses the used ledger
    assert "already used" in capsys.readouterr().err
    assert study.report() == 0
    result = study.result()
    assert not result["invalid"] and not result["evidence_starved"]
    primary = result["contrasts"][0]
    assert primary["estimate"] == 0.0 and primary["n"] == 3
    assert commands.released_primary(study.out) == primary["estimate"]
    calls = load_jsonl_file(study.out / "calls-v0.jsonl")
    assert len(calls) == 24 and {c["status"] for c in calls} == {"valid"}
    judgments = load_jsonl_file(study.out / "judgments-v0.jsonl")
    assert len(judgments) == 18 and {j["combined"] for j in judgments} == {"key"}
    markdown = (study.out / "result-v0.md").read_text()
    assert markdown.startswith("**UNREVIEWED**")
    confounds = markdown.index("A reviewer who submits more findings")
    assert confounds < markdown.index("## Attrition") < markdown.index("## Estimates")
    ledger = ScoreLedger(study.private / "score" / "ledger.jsonl",
                         __import__("hashlib").sha256(study.enrollment.read_bytes()).hexdigest())
    assert len(ledger.verify()) > 24
    # Reviewer bytes are identical across repeats and families within an artifact.
    store = CallStore(study.private / "score")
    for aid in load_json_file(study.enrollment)["artifacts"]:
        digests = {store.terminal(review_id(aid, f, r))["input_sha256"]
                   for f in ("anthropic", "google", "openai") for r in (1, 2)}
        assert len(digests) == 1


def test_empty_review_and_judge_batches(study):
    set_plan(study.plan, {f: {"review": "empty"} for f in ("anthropic", "google", "openai")})
    study.prepare()
    assert study.run() == 0
    assert study.report() == 0
    store = CallStore(study.private / "score")
    aid = load_json_file(study.enrollment)["artifacts"][0]
    message = (store.call_dir(judge_id(aid, "google")) / "message.txt").read_text()
    assert "BEGIN FINDINGS\n[]\nEND FINDINGS" in message
    assert store.terminal(judge_id(aid, "google"))["status"] == "valid"
    retention = {(r["slice"], r["level"]): r for r in study.result()["retention"]}
    assert retention[("all_reviews", "all")]["retained"] == 18


def test_starvation_exits_3(study):
    study.prepare()
    set_plan(study.plan, {"anthropic": {"review": "invalid"}})
    assert study.run() == 0
    assert study.report() == 3
    result = study.result()
    assert result["evidence_starved"] and not result["invalid"]
    assert (study.out / "result-v0.md").read_text().startswith("**EVIDENCE STARVED**\n\n**UNREVIEWED**")


def test_decisive_judge_lane_closure(study):
    study.prepare()
    set_plan(study.plan, {"google": {"judge": "auth_failure"}})
    assert study.run() == 0
    assert study.report() == 3
    result = study.result()
    assert result["invalid"] and result["evidence_starved"]
    calls = {c["call_id"]: c for c in load_jsonl_file(study.out / "calls-v0.jsonl")}
    google = [c for c in calls.values() if c["role"] == "judge" and c["family"] == "google"]
    assert {c["status"] for c in google} == {"auth_failure"}
    assert len({c["incident"] for c in google}) == 1
    assert sum(c["started"] for c in google) == 1
    openai = [c for c in calls.values() if c["role"] == "judge" and c["family"] == "openai"]
    assert {c["status"] for c in openai} <= {"valid", "aborted_after_invalid"}
    assert "aborted_after_invalid" in {c["status"] for c in openai}
    assert (study.out / "result-v0.md").read_text().startswith("**EVIDENCE STARVED**\n\n**INVALID**")


def test_interruption_then_continuation(study, monkeypatch):
    study.prepare()
    original = commands.Runner.run_wave
    calls = {"n": 0}

    def crashing(self, wave, phase):
        calls["n"] += 1
        if calls["n"] == 2:
            entry = wave[0]
            from scripts.eval.cross_review_study.core import exclusive_write_json, write_json_file
            exclusive_write_json(self.store.start_path(entry["call_id"]), {
                "call_id": entry["call_id"], "role": "review", "family": entry["family"],
                "artifact_id": entry["artifact_id"], "repeat": entry["repeat"],
                "start_utc": "2026-12-11T10:00:00.000000Z", "input_sha256": "0" * 64,
                "executable": str(study.stub)})
            write_json_file(self.store.call_dir(entry["call_id"]) / "process.json",
                            {"pid": 999999, "pgid": 999999, "executable": str(study.stub)})
            raise RuntimeError("simulated runner crash")
        return original(self, wave, phase)

    monkeypatch.setattr(commands.Runner, "run_wave", crashing)
    with pytest.raises(RuntimeError):
        study.run()
    monkeypatch.setattr(commands.Runner, "run_wave", original)
    assert study.run() == 1  # a used ledger needs --resume
    assert study.run("--resume") == 0
    assert study.report() in (0, 3)
    schedule = load_json_file(study.out / "schedule-v0.json")
    interrupted_id = schedule["review"][1][0]["call_id"]
    calls_out = {c["call_id"]: c for c in load_jsonl_file(study.out / "calls-v0.jsonl")}
    assert calls_out[interrupted_id]["status"] == "interrupted"
    assert calls_out[interrupted_id]["class"] == "infrastructure"
    assert len(calls_out) == 24


def test_second_live_runner_cannot_acquire_ledger(study):
    study.prepare()
    import hashlib

    ledger = ScoreLedger(study.private / "score" / "ledger.jsonl",
                         hashlib.sha256(study.enrollment.read_bytes()).hexdigest())
    ledger.acquire()
    try:
        assert study.run() == 1
    finally:
        ledger.release()


def test_verify_detects_tampering(study):
    study.prepare()
    packet = next((study.out / "packets").iterdir())
    packet.write_text(packet.read_text() + "x")
    assert study.main("verify", "--enrollment", str(study.enrollment), "--private", str(study.private)) == 1


def test_report_requires_terminal_entries(study, capsys):
    study.prepare()
    assert study.report() == 1
    assert "has no terminal receipt" in capsys.readouterr().err


def test_routing_export_refuses_until_amended(study, capsys):
    study.prepare()
    assert study.run() == 0
    rc = study.main("report", "--enrollment", str(study.enrollment), "--private", str(study.private),
                    "--out", str(study.out), "--routing-export", str(study.tmp / "routing"))
    assert rc == 1  # no frozen routing inventory to verify against
    assert study.report() == 0
    routing = load_jsonl_file(study.out / "routing-v0.jsonl")
    assert {r["status"] for r in routing} == {"unavailable"} and len(routing) == 3


def test_receipt_tampering_breaks_verification(study):
    study.prepare()
    assert study.run() == 0
    store = CallStore(study.private / "score")
    first = load_json_file(study.out / "schedule-v0.json")["review"][0][0]["call_id"]
    path = store.terminal_path(first)
    receipt = load_json_file(path)
    receipt["status"] = "schema_invalid"
    from scripts.eval.cross_review_study.core import write_json_file
    write_json_file(path, receipt)
    assert study.main("verify", "--enrollment", str(study.enrollment), "--private", str(study.private)) == 1
    assert study.report() == 1


def test_released_cards_and_registered_confounds(study):
    study.prepare()
    assert study.run() == 0
    assert study.report() == 0
    from scripts.eval.cross_review_study import reporting
    text = (REPO / PROTOCOL_RELPATH).read_text(encoding="utf-8")
    confounds = reporting.registered_confounds(REPO)
    assert confounds in text and confounds.startswith("A reviewer who submits more findings")
    assert confounds.endswith("Attrition is the first numerical result.")
    for aid in load_json_file(study.enrollment)["artifacts"]:
        card = load_json_file(study.out / "keys" / f"{aid}.card.json")
        commitment = load_json_file(study.out / "keys" / f"{aid}.json")
        from scripts.eval.cross_review_study.core import J, sha256_text
        assert sha256_text(J(card)) == commitment["card_sha256"]
        assert [row["id"] for row in card["evidence"]] == [f"E{i}" for i in range(1, len(card["evidence"]) + 1)]
        assert "refs" not in card["target"]


def test_preflight_rerun_reevaluates_stored_canaries_without_new_calls(study):
    assert study.main("screen", "--repo", str(study.repo.path), "--pr-archive", str(study.archive),
                      "--config", str(study.config), "--private", str(study.private)) == 0
    assert study.main("preflight", "--config", str(study.config), "--private", str(study.private)) == 0
    first = load_json_file(study.private / "preflight" / "capability-google.json")
    sentinel = (study.private / "preflight" / "sentinel-google" / "sentinel.txt").read_text()
    (study.private / "preflight" / "capability-google.json").unlink()
    state = json.loads((study.tmp / "stub" / "state.json").read_text())
    assert study.main("preflight", "--config", str(study.config), "--private", str(study.private)) == 0
    assert json.loads((study.tmp / "stub" / "state.json").read_text()) == state  # no new stub call
    assert load_json_file(study.private / "preflight" / "capability-google.json") == first
    assert (study.private / "preflight" / "sentinel-google" / "sentinel.txt").read_text() == sentinel
