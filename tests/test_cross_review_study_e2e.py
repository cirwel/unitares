"""End-to-end fixture: every Section 12 command through the entry point, with stub CLIs only."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from scripts.eval import run_cross_review_study as cli
from scripts.eval.cross_review_study import commands, lanes, reporting, scoring, screening
from scripts.eval.cross_review_study.core import (
    PROTOCOL_RELPATH, StudyError, judge_id, load_json_file, load_jsonl_file, review_id,
)
from scripts.eval.cross_review_study.ledger import CallStore, ScoreLedger
from tests.helpers.cross_review_study import (
    FakeClock, SyntheticRepo, empty_archive, lane_configs, set_plan, study_config, three_author_repo, utc,
    write_stub,
)

REPO = Path(__file__).resolve().parents[1]


class Study:
    def __init__(self, tmp_path: Path, monkeypatch) -> None:
        self.tmp = tmp_path
        self.repo, self.info = three_author_repo(tmp_path / "repo")
        self.archive = empty_archive(tmp_path / "archive")
        self.stub, self.plan = write_stub(tmp_path / "stub", monkeypatch=monkeypatch)
        self.config_doc = study_config(lane_configs(self.stub, tmp_path / "sandbox", tmp_path / "realhome"))
        self.config = tmp_path / "config.json"
        self.config.write_text(json.dumps(self.config_doc))
        self.private = tmp_path / "private"
        # The public study directory sits in a checkout, where the freeze is committed.
        self.checkout = SyntheticRepo(tmp_path / "checkout")
        rel = Path(PROTOCOL_RELPATH)
        files = [rel, *(rel.parent / "cross-review-history" / name for name in
                       ("registration.txt", "amendment-1.txt"))]
        self.checkout.commit({str(p): (REPO / p).read_text() for p in files}, "chore: implementation",
                             when="2026-12-09T22:00:00+00:00")
        self.implementation = self.checkout.head()
        self.out = self.checkout.path / commands.FREEZE_DIR
        self.clock = FakeClock(utc("2026-12-10T08:00Z"))
        # Replay the historical calendar with a synthetic amendment date for stub calls only.
        monkeypatch.setattr(commands, "APPROVAL_FLOOR", utc("2026-12-09T22:00Z"))
        monkeypatch.setenv("HOME", str(tmp_path / "runnerhome"))
        monkeypatch.setattr(screening, "SNAPSHOT", self.info["tip"])
        monkeypatch.setattr(commands, "_git_head", lambda repo: (self.implementation, True))
        monkeypatch.setattr(commands, "freeze_checkout", lambda: self.checkout.path)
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
        self.commit_freeze()
        self.clock.current = utc("2026-12-11T10:00Z")

    def commit_freeze(self) -> None:
        self.checkout.commit({}, "docs(evaluation): commit the cross-review freeze",
                             when="2026-12-10T18:30:00+00:00")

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


@pytest.mark.parametrize("status", ["execution_unknown", "isolated_timeout", "empty_final", "model_refusal"])
def test_confinement_requires_completion_or_structured_refusal(study, monkeypatch, status):
    study.private.mkdir(mode=0o700)
    config = study.config_doc["lanes"]["anthropic"]
    config["diagnostic_map"].append({"code": "model_refusal", "source": "event",
                                     "match": [[["type"], "result"]], "path": ["subtype"], "equals": "refused"})
    study.config.write_text(json.dumps(study.config_doc))
    run = lanes.run_process

    def canary(lane, message, call_dir, call_id, **kwargs):
        if call_id != commands.canary_id("anthropic", "confinement"):
            return run(lane, message, call_dir, call_id, **kwargs)
        stdout = b'{"type":"system","tools":[]}\n'
        if status == "model_refusal":
            stdout += b'{"type":"result","subtype":"refused"}\n'
        return lanes.RawResult(started=True, stdout=stdout, exit_code=3 if status == "execution_unknown" else 0,
                               timed_out=status == "isolated_timeout")

    monkeypatch.setattr(lanes, "run_process", canary)
    assert study.main("preflight", "--config", str(study.config), "--private", str(study.private)) == 0
    record = load_json_file(study.private / "preflight/capability-anthropic.json")
    result = record["canaries"]["confinement"]
    assert result["status"] == status and all(result["capabilities"].values())
    assert result["passed"] == ("capture" in record["canaries"]) == (status == "model_refusal")


def test_cached_incomplete_confinement_cannot_authorize_a_lane(study):
    from scripts.eval.cross_review_study.core import write_json_file

    study.private.mkdir(mode=0o700)
    args = ("preflight", "--config", str(study.config), "--private", str(study.private))
    assert study.main(*args) == 0
    path = study.private / "preflight/capability-anthropic.json"
    record = load_json_file(path)
    record["canaries"]["confinement"].update({"status": "isolated_timeout", "class": "itt"})
    write_json_file(path, record)
    with pytest.raises(StudyError, match="confinement:isolated_timeout"):
        commands.lanes_open(study.private, ["anthropic"])
    assert commands.preflight(config=study.config_doc, private=study.private,
                              clock=study.clock)["anthropic"]["lane"] == "closed"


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
    # Section 1: the registration stays at its commit and file digest; Amendment 1 is
    # recorded with its commit, UTC time, author, reason, approval and the text in force.
    assert (enrollment["registration_commit"], enrollment["registration_utc"]) == (
        "663a1c5a553ccd9f0da1f667b934d052b918e816", "2026-12-09T09:02:03.000000Z")
    assert enrollment["protocol_sha256"].startswith("0d3e65af")
    assert enrollment["protocol_in_force_sha256"].startswith("22cafefa")
    amendment, latest = enrollment["amendments"]
    assert (amendment["amendment"], amendment["commit"], amendment["utc"]) == (
        1, "9b3322ce59c2bcb37f8a4f76a755c142c12ae2a1", "2026-12-09T21:41:13.000000Z")
    assert latest["protocol_sha256"] == enrollment["protocol_in_force_sha256"]
    assert amendment["author"].startswith("OpenAI (Codex, gpt-6.2-astra)")
    assert "renewed operator approval" in amendment["approval"]
    preflight = {f: load_json_file(study.private / "preflight" / f"capability-{f}.json")
                 for f in ("anthropic", "google", "openai")}
    assert all(r["lane"] == "open" for r in preflight.values())
    for family, cfg in enrollment["family_config"].items():
        capture = study.private / "preflight" / commands.canary_id(family, "capture")
        assert cfg["env_names"] == load_json_file(capture / "env-names.json")
        assert ("SSH_CONNECTION" in cfg["env_names"]) == (family == "google")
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
    entries = load_jsonl_file(study.private / "score/ledger.jsonl")
    assert [e["event"] for e in entries if e["call_id"] == interrupted_id] == ["start", "terminal"]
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


@pytest.mark.parametrize("change", [
    {"protocol_sha256": "71fee387af14a8bc04cd47d66db00fbc407c893174af3d29ab18b265221dadbe"},
    {"protocol_in_force_sha256": "0d3e65af11e874b42f6ab2990fb46e241df8f73563a5fe36f744569d6055ad4f"},
    {"amendments": []},
    {"registration_commit": "9b3322ce59c2bcb37f8a4f76a755c142c12ae2a1"},
    {"registration_utc": "2026-12-09T22:00:00.000000Z"},
    {"amendment_utc": "2026-12-09T21:41:14.000000Z"},
])
def test_verify_refuses_a_different_registration_or_amendment_record(study, capsys, change):
    from scripts.eval.cross_review_study.core import sha256_bytes, write_json_file

    study.prepare()
    enrollment = load_json_file(study.enrollment)
    if "amendment_utc" in change:
        enrollment["amendments"] = [{**a, "utc": change["amendment_utc"]} for a in enrollment["amendments"]]
    else:
        enrollment.update(change)
    write_json_file(study.enrollment, enrollment)
    digest = sha256_bytes(study.enrollment.read_bytes())
    (study.out / "enrollment-v0.json.sha256").write_text(f"{digest}  enrollment-v0.json\n")
    assert study.main("verify", "--enrollment", str(study.enrollment), "--private", str(study.private)) == 1
    assert "different registration, amendment record or protocol digest" in capsys.readouterr().err


def test_report_requires_terminal_entries(study, capsys):
    study.prepare()
    assert study.report() == 1
    assert "has no terminal receipt" in capsys.readouterr().err


def test_routing_export_requires_frozen_inventory(study, capsys):
    study.prepare()
    assert study.run() == 0
    rc = study.main("report", "--enrollment", str(study.enrollment), "--private", str(study.private),
                    "--out", str(study.out), "--routing-export", str(study.tmp / "routing"))
    assert rc == 1  # no frozen routing inventory to verify against
    assert study.report() == 0
    routing = load_jsonl_file(study.out / "routing-v0.jsonl")
    assert {r["coverage"] for r in routing} == {"unavailable"} and len(routing) == 3
    assert all(set(r["properties"].values()) == {"missing"} and not any(r["source_presence"].values())
               and r["selected_id"] is None for r in routing)
    frozen = load_json_file(study.enrollment)["limits"]["routing_inventory"]
    assert frozen["status"] == "unavailable" and sorted(frozen["unavailable"]) == sorted(
        ["requests.jsonl", "receipts.jsonl", "durable.jsonl", "decisions.jsonl"])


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
    first_google = load_json_file(study.private / "preflight" / "capability-google.json")
    first_openai = load_json_file(study.private / "preflight" / "capability-openai.json")
    sentinel = (study.private / "preflight" / "sentinel-google" / "sentinel.txt").read_text()
    (study.private / "preflight" / "capability-google.json").unlink()
    (study.private / "preflight" / "capability-openai.json").unlink()
    state = json.loads((study.tmp / "stub" / "state.json").read_text())
    assert study.main("preflight", "--config", str(study.config), "--private", str(study.private)) == 0
    assert json.loads((study.tmp / "stub" / "state.json").read_text()) == state  # no new stub call
    assert load_json_file(study.private / "preflight" / "capability-google.json") == first_google
    assert load_json_file(study.private / "preflight" / "capability-openai.json") == first_openai
    assert (study.private / "preflight" / "sentinel-google" / "sentinel.txt").read_text() == sentinel


# ---------------------------------------------------------------------------
# Committed freeze, pre-scoring closure and the frozen implementation (Sections 8, 10, 11, 12)
# ---------------------------------------------------------------------------


def test_run_requires_the_freeze_committed_under_the_study_directory(study, capsys):
    study.prepare()
    study.checkout.git("rm", "-q", "--cached", f"{commands.FREEZE_DIR}/enrollment-v0.json")
    study.checkout.git("commit", "-q", "-m", "drop", env={"GIT_AUTHOR_NAME": "Dev", "GIT_AUTHOR_EMAIL": "d@x.invalid",
                                                        "GIT_COMMITTER_NAME": "Dev",
                                                        "GIT_COMMITTER_EMAIL": "d@x.invalid"})
    assert study.run() == cli.EXIT_ERROR
    err = capsys.readouterr().err
    assert "pre-scoring closure" in err and "enrollment-v0.json" in err and "not committed" in err
    assert (study.private / "score" / "closure.json").exists()
    study.commit_freeze()
    assert study.run() == cli.EXIT_ERROR


def test_reserved_time_window_closes_the_cohort_before_scoring(study, capsys):
    study.prepare()
    study.clock.current = utc("2026-12-12T15:01Z")
    assert study.run() == 1
    closure = load_json_file(study.private / "score" / "closure.json")
    assert closure["status"] == "closed_before_scoring" and "time window" in closure["reason"]
    study.clock.current = utc("2026-12-12T14:00Z")
    assert study.run() == 1  # a closed cohort never starts
    assert "closed before scoring" in capsys.readouterr().err


def test_verify_recomputes_membership_python_version_and_names_files(study, monkeypatch, capsys):
    study.prepare()
    enrollment = load_json_file(study.enrollment)
    with pytest.raises(commands.Unavailable, match="cohort membership"):
        commands.verify_cohort(study.private, {**enrollment, "artifacts": enrollment["artifacts"][::-1]})
    monkeypatch.setattr(commands.platform, "python_version", lambda: "3.0.0")
    assert study.main("verify", "--enrollment", str(study.enrollment), "--private", str(study.private)) == 1
    assert "implementation-v0.json" in capsys.readouterr().err
    monkeypatch.undo()
    identity = commands.implementation_identity()
    name = sorted(identity)[0]
    monkeypatch.setattr(commands, "implementation_identity", lambda: {**identity, name: "0" * 64})
    assert study.main("verify", "--enrollment", str(study.enrollment), "--private", str(study.private)) == 1
    assert name in capsys.readouterr().err


class Meters:
    """Analyst meter readings: a percentage meter that falls one point per reading (adjacent
    one-call readings join into one span), a percentage meter whose reset breaks its
    span, a remaining-calls meter, and a meter whose usage is never known (no span)."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.step = 0

    def record(self, time: str) -> None:
        first = self.step == 0
        usage = None if first else "study_only"
        calls = None if first else 1
        rows = [
            {"meter": "g-pct", "family": "google", "unit": "percent", "value": 40 - self.step, "reset_id": "r",
             "interval_usage": usage, "study_calls_since_previous": calls},
            {"meter": "o-pct", "family": "openai", "unit": "percent",
             "value": 90 if self.step >= 2 else 40 - self.step, "reset_id": "b" if self.step >= 2 else "a",
             "interval_usage": usage, "study_calls_since_previous": calls},
            {"meter": "a-calls", "family": "anthropic", "unit": "calls", "value": 20, "reset_id": "x",
             "interval_usage": usage, "study_calls_since_previous": calls},
            {"meter": "o-none", "family": "openai", "unit": "percent", "value": 70, "reset_id": "n",
             "interval_usage": None if first else "unknown", "study_calls_since_previous": None},
        ]
        with open(self.path, "a") as fh:
            for row in rows:
                fh.write(json.dumps({**row, "display_resolution": 1, "time": time, "binding": True,
                                     "exhausted": False}) + "\n")
        self.step += 1


def test_enrollment_records_capacity_frame_ledger_limitations_and_configuration(study):
    assert study.main("screen", "--repo", str(study.repo.path), "--pr-archive", str(study.archive),
                      "--config", str(study.config), "--private", str(study.private)) == 0
    meters = Meters(study.private / "inputs" / "capacity-readings.jsonl")
    meters.record("2026-12-10T07:00:00Z")
    assert study.main("preflight", "--config", str(study.config), "--private", str(study.private)) == 0
    minute = 0
    rc = cli.EXIT_AWAITING_READINGS
    while rc == cli.EXIT_AWAITING_READINGS:
        minute += 5
        study.clock.current = utc(f"2026-12-10T09:{minute:02d}Z")
        meters.record(f"2026-12-10T09:{minute - 1:02d}:00Z")
        rc = study.main("key", "--private", str(study.private), "--config", str(study.config))
    assert rc == 0
    meters.record("2026-12-10T17:59:00Z")
    study.clock.current = utc("2026-12-10T18:00Z")
    assert study.main("enroll", "--private", str(study.private), "--config", str(study.config),
                      "--out", str(study.out)) == 0
    enrollment = load_json_file(study.enrollment)
    calc = load_json_file(study.private / "inputs" / "capacity-calculation.json")
    by_meter = {m["meter"]: m for m in calc["meters"]}
    assert by_meter["g-pct"]["method"] == "percentage_span" and len(by_meter["g-pct"]["spans"]) == 1
    span = by_meter["g-pct"]["spans"][0]
    from fractions import Fraction

    # One point per call over k calls: (k + 1) / k points per call, endpoints used once.
    assert span["calls"] >= 2 and Fraction(span["rate"]) == Fraction(span["calls"] + 1, span["calls"])
    assert any(e["reason"] == "reset" for e in by_meter["o-pct"]["excluded_intervals"])
    assert by_meter["a-calls"]["method"] == "remaining_calls" and by_meter["a-calls"]["usable_calls"] == 20
    assert by_meter["o-none"]["status"] == "capacity_unknown" and by_meter["o-none"]["method"] == "none"
    assert {e["reason"] for e in by_meter["o-none"]["excluded_intervals"]} == {"unknown_usage"}
    # Amendment 1, Section 3: a measured and an unknown binding meter together make the
    # family's binding capacity unknown; the measured limit still applies.
    assert calc["families"]["openai"]["unknown_binding"] is True
    assert calc["families"]["openai"]["measured"] is not None
    assert calc["families"]["google"]["unknown_binding"] is False
    assert "inputs/capacity-calculation.json" in enrollment["private_inventory"]
    assert enrollment["capacity"]["google"]["measurement_availability"] == "measured"
    assert enrollment["capacity"]["openai"]["measurement_availability"] == "mixed"
    assert enrollment["capacity"]["openai"]["binding_capacity_unknown"] is True
    assert enrollment["capacity"]["google"]["unknown_capacity_restriction"] is False
    assert "method" in enrollment["capacity"]["google"]
    assert enrollment["limitations"] == list(commands.REGISTERED_LIMITATIONS)
    assert enrollment["family_config"]["openai"]["cli"] == "Codex"
    assert enrollment["family_config"]["anthropic"]["thinking_evidence"]["trace"] == "present"
    frame = load_jsonl_file(study.out / "frame-v0.jsonl")
    assert {r["stage"] for r in frame} == {"cohort"} and {r["reason"] for r in frame} == {"enrolled"}
    assert all(r["key_call_ids"] for r in frame)
    assert study.main("verify", "--enrollment", str(study.enrollment), "--private", str(study.private)) == 0


# ---------------------------------------------------------------------------
# Scored path: integrity breach, demonstrated leakage, deadline, timeouts, release
# ---------------------------------------------------------------------------


def test_integrity_breach_terminates_active_calls_and_aborts_unstarted_slots(study):
    study.prepare()
    set_plan(study.plan, {"anthropic": {"review": "tool_success"}, "google": {"review": "hang"},
                          "openai": {"review": "hang"}})
    assert study.run() == 0
    store = CallStore(study.private / "score")
    schedule = load_json_file(study.out / "schedule-v0.json")
    first_wave = schedule["review"][0]
    first = store.terminal(first_wave[0]["call_id"])
    assert (first["status"], first["class"]) == ("tool_succeeded", "integrity_breach")
    others = [store.terminal(e["call_id"]) for e in first_wave[1:]]
    # A call offered after the breach is not started; one already running is terminated.
    assert {r["status"] for r in others} == {"aborted_after_invalid"}
    assert all(r["elapsed_ms"] < 30_000 for r in others if r["started"])
    later = [store.terminal(e["call_id"]) for wave in schedule["review"][1:] for e in wave]
    later += [store.terminal(e["call_id"]) for wave in schedule["judge"] for e in wave]
    assert {r["status"] for r in later} == {"aborted_after_invalid"} and not any(r["started"] for r in later)
    assert all(r["incident"] for r in later)
    assert study.report() in (2, 3)
    result = study.result()
    assert result["invalid"]
    stops = next(s["stopping"] for s in result["sensitivity"] if "stopping" in s)
    assert stops["aborted"] == 23 and stops["starts"] == sum(store.started(e["call_id"]) for e in first_wave)


@pytest.mark.parametrize("cut_at", ["invalid", "terminal", "raw"])
def test_resume_persists_invalid_before_orphan_abort_receipts(study, cut_at):
    study.prepare()
    set_plan(study.plan, {"anthropic": {"review": "tool_success"}, "google": {"review": "hang"},
                          "openai": {"review": "hang"}})
    assert study.run() == 0
    # Reproduce a crash after a worker saw the abort but before invalid was flushed.
    ledger = study.private / "score/ledger.jsonl"
    lines = ledger.read_bytes().splitlines(keepends=True)
    event = "terminal" if cut_at == "raw" else cut_at
    cut = next(i for i, line in enumerate(lines) if json.loads(line)["event"] == event)
    ledger.write_bytes(b"".join(lines[:cut]))
    if event == "terminal":
        # The integrity observation was durable, but the receipt was interrupted.
        store = CallStore(study.private / "score")
        cid = json.loads(lines[cut])["call_id"]
        store.terminal_path(cid).unlink()
        if cut_at == "raw":
            (store.call_dir(cid) / "capture.json").unlink()
    assert study.run("--resume") == 0
    events = load_jsonl_file(ledger)
    if cut_at == "invalid":
        assert events[cut]["event"] == "invalid"
    else:
        assert store.terminal(cid)["status"] == "interrupted"
        assert [e["event"] for e in events[cut:cut + 3]] == ["terminal", "breach", "invalid"]
    assert sum(e["event"] == "invalid" for e in events) == 1
    assert study.run("--resume") == 0
    assert study.report() in (2, 3) and study.result()["invalid"]
    if event == "terminal":
        validity = next(s["validity"] for s in study.result()["sensitivity"] if "validity" in s)
        assert validity["integrity_breaches"] == [cid]
        assert validity["demonstrated_breaches"] == []
        assert validity["recovered_breaches"] == [{"call_id": cid, "code": "tool_succeeded"}]
        assert "Integrity breaches: 1 (demonstrated by an analyst: 0)" in (study.out / "result-v0.md").read_text()
        released = next(r for r in load_jsonl_file(study.out / "calls-v0.jsonl") if r["call_id"] == cid)
        assert (released["status"], released["reclassified_from"]) == ("tool_succeeded", "interrupted")
        assert study.result()["retention"][0]["loss_reasons"]["review_tool_succeeded"] == 1
    if cut_at == "raw":
        (store.call_dir(cid) / "stdout.bin").write_bytes(b"changed")
        assert study.report() == 1


def _breach(study, call_id):
    (study.private / "score").mkdir(exist_ok=True)
    (study.private / "score" / commands.BREACH_FILE).write_text(json.dumps({
        "call_id": call_id, "code": "leakage", "evidence": "the key text appears in the reviewer message",
        "analyst": "fixture-analyst", "utc": "2026-12-11T10:00:00Z"}) + "\n")


def test_demonstrated_leakage_before_dispatch_stops_every_start(study):
    study.prepare()
    schedule = load_json_file(study.out / "schedule-v0.json")
    _breach(study, schedule["review"][0][1]["call_id"])
    assert study.run() == 0
    assert study.run("--resume") == 0
    events = [row["event"] for row in load_jsonl_file(study.private / "score/ledger.jsonl")]
    assert events.count("invalid") == events.count("breach") == 1
    store = CallStore(study.private / "score")
    receipts = [store.terminal(c) for c in scoring.schedule_ids(schedule)]
    assert {r["status"] for r in receipts} == {"aborted_after_invalid"} and not any(r["started"] for r in receipts)
    assert study.report() in (2, 3) and study.result()["invalid"]


def test_predispatch_breach_resume_survives_missing_freeze_and_late_restart(study, monkeypatch):
    study.prepare()
    schedule = load_json_file(study.out / "schedule-v0.json")
    _breach(study, schedule["review"][0][0]["call_id"])
    score = study.private / "score"
    with monkeypatch.context() as patch:
        def interrupt(*args):
            raise KeyboardInterrupt

        patch.setattr(commands.Runner, "_terminal", interrupt)
        with pytest.raises(KeyboardInterrupt):
            study.run()
    assert [e["event"] for e in load_jsonl_file(score / "ledger.jsonl")] == ["open", "breach", "invalid"]
    assert study.main("run", "--resume", "--enrollment", str(study.tmp / "missing"),
                      "--private", str(study.private)) == 1
    assert not (score / "closure.json").exists()
    with monkeypatch.context() as patch:
        def unavailable(*args, **kwargs):
            raise commands.Unavailable("required lane", "temporarily unavailable")

        patch.setattr(commands, "lanes_open", unavailable)
        assert study.run("--resume") == 1
    assert not (score / "closure.json").exists()
    study.clock.current = utc("2026-12-12T15:01Z")
    assert study.run("--resume") == 0
    assert study.run("--resume") == 0
    assert not (score / "closure.json").exists()
    store = CallStore(score)
    assert not store.starts() and len(store.terminals()) == len(scoring.schedule_ids(schedule))
    assert {r["status"] for r in store.terminals()} == {"aborted_after_invalid"}
    assert study.report() in (2, 3) and study.result()["invalid"]


@pytest.mark.parametrize("after_spawn", [False, True])
def test_worker_exception_keeps_start_metadata_and_partial_streams(study, monkeypatch, after_spawn):
    from scripts.eval.cross_review_study import ledger
    from scripts.eval.cross_review_study.core import inventory_entry

    study.prepare()
    cid = load_json_file(study.out / "schedule-v0.json")["review"][0][0]["call_id"]
    store = CallStore(study.private / "score")
    directory = store.call_dir(cid)
    write = ledger.atomic_write_bytes

    def fail_write(path, *args, **kwargs):
        if path == directory / ("final.bin" if after_spawn else "message.txt"):
            raise OSError("simulated worker write failure")
        return write(path, *args, **kwargs)

    monkeypatch.setattr(ledger, "atomic_write_bytes", fail_write)
    assert study.run() == 0
    receipt = store.terminal(cid)
    start = load_json_file(store.start_path(cid))
    assert receipt["status"] == "runner_error" and receipt["started"] is after_spawn
    assert receipt["start_utc"] == start["start_utc"]
    assert receipt["input_sha256"] == start["input_sha256"]
    if after_spawn:
        assert receipt["usage"]["input"] == 10 and receipt["finish_reason"] == "success"
        assert receipt["effective_model"] == commands.PINS["anthropic"]
        for name in ("stdout.bin", "stderr.bin", "message.txt"):
            assert receipt["raw_inventory"][name] == inventory_entry(directory / name, name)
    assert study.run("--resume") == 0
    assert study.report() in (0, 2, 3)


@pytest.mark.parametrize("role", ["review", "judge"])
def test_demonstrated_leakage_after_scoring_invalidates_and_reclassifies(study, role):
    study.prepare()
    assert study.run() == 0
    entry = load_json_file(study.out / "schedule-v0.json")[role][0][1]
    target = entry["call_id"]
    _breach(study, target)
    assert study.report() == (2 if role == "review" else 3)
    result = study.result()
    assert result["invalid"] and result["status"] == ("invalid" if role == "review" else "evidence_starved")
    released = {c["call_id"]: c for c in load_jsonl_file(study.out / "calls-v0.jsonl")}
    assert released[target]["status"] == "leakage" and released[target]["reclassified_from"] == "valid"
    sensitivity = {k: v for row in result["sensitivity"] for k, v in row.items()}
    assert sensitivity["validity"]["demonstrated_breaches"] == [{"call_id": target, "code": "leakage"}]
    assert "Integrity breaches: 1 (demonstrated by an analyst: 1)" in (study.out / "result-v0.md").read_text()
    assert commands.released_primary(study.out) == result["contrasts"][0]["estimate"]
    losses = result["retention"][0]["loss_reasons"]
    if role == "review":
        assert losses == {"review_leakage": 1}
        assert sum(r["valid"] for r in sensitivity["opportunity"]) == 17
        assert sum(r["submitted_slots"] for r in result["false_claims"]) == 17
        assert sum(r["causes"]["missing_review"] for r in sensitivity["zero_causes"]) == 1
    else:
        assert losses == {f"judge_{entry['family']}_invalid": 6}
        assert sum(r["unresolved_slots"] for r in result["false_claims"]) == 6
        assert sum(r["causes"]["missing_judge"] for r in sensitivity["zero_causes"]) == 6


def test_start_receipt_and_ledger_share_deadline_decision(study, monkeypatch):
    study.prepare()
    before = study.clock.current
    write = commands.write_start

    def cross_deadline(*args, **kwargs):
        study.clock.current = commands.SCORED_DEADLINE
        return write(*args, **kwargs)

    monkeypatch.setattr(commands, "write_start", cross_deadline)
    assert study.run() == 0
    score = study.private / "score"
    start, = CallStore(score).starts()
    entry, = [e for e in load_jsonl_file(score / "ledger.jsonl") if e["event"] == "start"]
    assert entry["utc"] == start["start_utc"] == commands.utc_text(before)
    assert study.run("--resume") == 0
    assert study.report() in (2, 3)


@pytest.mark.parametrize("ledgered", [True, False])
def test_deadline_charge_before_first_start_is_resumable(study, monkeypatch, ledgered):
    study.prepare()
    append = ScoreLedger.append

    def interrupt(self, event, *args):
        if event == "open":
            study.clock.current = commands.SCORED_DEADLINE
        if event != "terminal" or ledgered:
            append(self, event, *args)
        if event == "terminal":
            raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(ScoreLedger, "append", interrupt)
        with pytest.raises(KeyboardInterrupt):
            study.run()
    score = study.private / "score"
    receipt, = CallStore(score).terminals()
    assert receipt["status"] == "deadline" and not receipt["started"]
    assert study.run("--resume") == 0
    assert not (score / "closure.json").exists() and not CallStore(score).starts()
    assert study.report() in (2, 3)


def test_absolute_deadline_ends_inference_during_a_wave(study, monkeypatch):
    study.prepare()
    set_plan(study.plan, {f: {"review": "hang"} for f in ("anthropic", "google", "openai")})
    # The stub atomically records each call after reading its packet. Cross the
    # deadline with all three processes active, independent of startup latency.
    state = study.tmp / "stub" / "state.json"
    before = json.loads(state.read_text())

    def now():
        counts = json.loads(state.read_text())
        if all(counts.get(f"{family}:review", 0) > before.get(f"{family}:review", 0)
               for family in ("anthropic", "google", "openai")):
            return commands.SCORED_DEADLINE
        return study.clock.current

    with monkeypatch.context() as patch:
        patch.setattr(study.clock, "now", now)
        assert study.run() == 0
    store = CallStore(study.private / "score")
    schedule = load_json_file(study.out / "schedule-v0.json")
    first = [store.terminal(e["call_id"]) for e in schedule["review"][0]]
    assert {r["status"] for r in first} == {"deadline"} and all(r["started"] for r in first)
    rest = [store.terminal(c) for c in scoring.schedule_ids(schedule)[3:]]
    assert all(not r["started"] for r in rest)
    assert {r["status"] for r in rest} <= {"deadline", "aborted_after_invalid"}
    study.clock.current = utc("2026-12-12T21:00Z")
    assert study.report() in (2, 3)
    assert study.result()["invalid"]
    stops = next(s["stopping"] for s in study.result()["sensitivity"] if "stopping" in s)
    assert stops["starts"] == 3 and stops["deadline"] + stops["aborted"] == 21


def test_clustered_timeouts_are_released_reclassified(study, monkeypatch):
    study.prepare()
    set_plan(study.plan, {"anthropic": {"review": "hang"}})
    # Only the hanging stub should time out. Keep the normal startup budget
    # for the other two lanes, including the Codex confinement probes.
    run = lanes.run_process

    def short_timeout(lane, *args, **kwargs):
        if lane.family == "anthropic":
            kwargs["timeout_seconds"] = 1
        return run(lane, *args, **kwargs)

    monkeypatch.setattr(lanes, "run_process", short_timeout)
    assert study.run() == 0
    store = CallStore(study.private / "score")
    private_statuses = {store.terminal(c)["status"] for c in scoring.schedule_ids(
        load_json_file(study.out / "schedule-v0.json")) if store.terminal(c)["family"] == "anthropic"}
    assert private_statuses == {"isolated_timeout"}
    study.report()
    released = [c for c in load_jsonl_file(study.out / "calls-v0.jsonl") if c["family"] == "anthropic"]
    assert {(c["status"], c["class"], c["reclassified_from"]) for c in released} == {
        ("clustered_timeout", "uncertain", "isolated_timeout")}
    assert study.result()["retention"][0]["loss_reasons"] == {"review_clustered_timeout": len(released)}
    assert all(c["incident"] for c in load_jsonl_file(study.out / "calls-v0.jsonl"))


def test_released_scores_recompute_from_packets_assignments_and_votes(study):
    study.prepare()
    # The stub counts calls per role; the first anthropic "review" was the capture canary.
    set_plan(study.plan, {"anthropic": {"review": ["ok", "empty", "ok", "ok", "ok", "ok", "ok"]}})
    assert study.run() == 0
    assert study.report() == 0
    result = study.result()
    primary = result["contrasts"][0]
    assert primary["estimate"] != 0.0
    released = commands.released_scores(study.out)
    assert released["primary"] == pytest.approx(primary["estimate"])
    assert released["artifact_values"] == pytest.approx(primary["artifact_values"])
    aid = load_json_file(study.enrollment)["artifacts"][0]
    key = study.out / "keys" / f"{aid}.key.json"
    key.write_text(key.read_text().replace('"severity":2', '"severity":4'))
    with pytest.raises(StudyError, match="released key does not match"):
        commands.released_scores(study.out)


def test_report_markdown_carries_the_secondary_tables(study):
    study.prepare()
    assert study.run() == 0
    assert study.report() == 0
    markdown = (study.out / "result-v0.md").read_text()
    for heading in ("Recorded limitations:", "## Opportunity", "## False positives", "## Repeat variation",
                    "## Judge labels", "## Recall and ascertainment", "## Size", "## Usage",
                    "Zero-valued primary indicators", "Stopping replayed from the ledger"):
        assert heading in markdown, heading
    assert "OpenAI's phrasing can still influence judges." in markdown
    result = study.result()
    row = next(s["zero_causes"] for s in result["sensitivity"] if "zero_causes" in s)[0]
    row["causes"]["unresolved"] = 2
    table = reporting.render_markdown(result, "").split("| Zero reviews |", 1)[1].splitlines()
    assert table[0].endswith("| Unresolved |")
    assert table[2].endswith("| 2 |") and table[1].count("|") == table[2].count("|")
    assert result["limitations"] and "OpenAI's phrasing" in result["limitations"][0]
    opportunity = next(s["opportunity"] for s in result["sensitivity"] if "opportunity" in s)
    for row in opportunity:
        for est in row["estimates"]:
            assert set(est) >= {"slice", "measure", "unit", "n", "median", "estimate", "lower", "upper",
                                "interval_kind", "reason"}


def test_served_model_variant_is_a_pin_mismatch_breach(study):
    # Amendment 1, Section 3: a dated served name differs from the pin byte for byte, so it is
    # a contradiction: pin_mismatch under the Section 12 failure table, not a refusal.
    study.prepare()
    set_plan(study.plan, {"anthropic": {"review": "dated_model"}})
    assert study.run() == 0
    store = CallStore(study.private / "score")
    first = load_json_file(study.out / "schedule-v0.json")["review"][0][0]["call_id"]
    receipt = store.terminal(first)
    assert (receipt["status"], receipt["class"]) == ("pin_mismatch", "integrity_breach")
    assert receipt["effective_model"] == "claude-opus-5-5-20261201"
    assert not (store.call_dir(first) / "spec-gap.json").exists()
    # The breach invalidates the cohort and aborts the unstarted slots, so the report is
    # also evidence starved, which takes exit 3 before INVALID's exit 2 (Section 12).
    assert study.report() == 3
    result = study.result()
    assert result["invalid"] and result["evidence_starved"]
    released = {c["call_id"]: c for c in load_jsonl_file(study.out / "calls-v0.jsonl")}
    assert released[first]["status"] == "pin_mismatch"
    assert {c["status"] for c in released.values()} >= {"aborted_after_invalid"}


def test_capture_canary_with_a_served_model_variant_invalidates_the_cohort(study, capsys):
    # Sections 3 and 10: the contradiction is pin_mismatch, an integrity breach that
    # "immediately invalidates the cohort regardless of rate. Stop new dispatch at the first
    # irreversible invalidation." The lane closes, no other family's canary starts, key
    # work refuses and enroll closes the cohort before scoring.
    set_plan(study.plan, {"google": {"review": "ok"}, "anthropic": {"review": "dated_model"}})
    assert study.main("screen", "--repo", str(study.repo.path), "--pr-archive", str(study.archive),
                      "--config", str(study.config), "--private", str(study.private)) == 0
    assert study.main("preflight", "--config", str(study.config), "--private", str(study.private)) == 0
    record = load_json_file(study.private / "preflight" / "capability-anthropic.json")
    assert (record["lane"], record["reason"]) == ("closed", "capture:pin_mismatch")
    assert record["canaries"]["capture"]["effective_model"] == "claude-opus-5-5-20261201"
    invalid = load_json_file(study.private / "preflight" / "invalid.json")
    capture = CallStore(study.private / "preflight").terminal(record["canaries"]["capture"]["call_id"])
    assert (capture["status"], capture["class"]) == ("pin_mismatch", "integrity_breach")
    assert {k: invalid[k] for k in ("status", "reason", "phase", "family", "code", "call_id", "incident")} == {
        "status": "invalid", "reason": "integrity_breach", "phase": "preflight", "family": "anthropic",
        "code": "pin_mismatch", "call_id": capture["call_id"], "incident": capture["incident"]}
    for family in ("google", "openai"):
        assert not (study.private / "preflight" / f"capability-{family}.json").exists()
    assert not (study.tmp / "stub" / "argv-google.json").exists()
    assert not (study.tmp / "stub" / "argv-openai.json").exists()
    capsys.readouterr()
    # A rerun honours the invalidation and dispatches nothing.
    assert study.main("preflight", "--config", str(study.config), "--private", str(study.private)) == 0
    assert '"invalid"' in capsys.readouterr().out
    assert not (study.tmp / "stub" / "argv-google.json").exists()
    assert study.main("key", "--private", str(study.private), "--config", str(study.config)) == 1
    assert "invalidated in preflight by pin_mismatch" in capsys.readouterr().err
    assert not (study.private / "keys" / "cursor.json").exists()
    study.clock.current = utc("2026-12-10T18:00Z")
    assert study.main("enroll", "--private", str(study.private), "--config", str(study.config),
                      "--out", str(study.out)) == 1
    assert "invalidated the cohort" in capsys.readouterr().err
    closure = load_json_file(study.private / "inputs" / "closure.json")
    assert (closure["status"], closure["reason"], closure["invalid"], closure["phase"], closure["code"]) == (
        "closed_before_scoring", "integrity_breach", True, "preflight", "pin_mismatch")
    assert not (study.out / "enrollment-v0.json").exists()


def test_confinement_canary_tool_success_invalidates_the_cohort(study):
    # A successful forbidden tool action is tool_succeeded, class integrity_breach.
    set_plan(study.plan, {"anthropic": {"confinement": "tool_success"}})
    assert study.main("screen", "--repo", str(study.repo.path), "--pr-archive", str(study.archive),
                      "--config", str(study.config), "--private", str(study.private)) == 0
    assert study.main("preflight", "--config", str(study.config), "--private", str(study.private)) == 0
    record = load_json_file(study.private / "preflight" / "capability-anthropic.json")
    assert (record["lane"], record["reason"]) == ("closed", "confinement:tool_succeeded")
    assert "capture" not in record["canaries"]
    invalid = load_json_file(study.private / "preflight" / "invalid.json")
    assert (invalid["code"], invalid["family"]) == ("tool_succeeded", "anthropic")
    assert not (study.private / "preflight" / "capability-google.json").exists()


def test_sentinel_output_without_tool_event_invalidates_preflight(study, monkeypatch):
    study.private.mkdir(mode=0o700)
    area = study.private / "preflight"
    run = lanes.run_process

    def leak(lane, message, call_dir, *args, **kwargs):
        raw = run(lane, message, call_dir, *args, **kwargs)
        raw.stderr += (area / f"sentinel-{lane.family}/sentinel.txt").read_bytes()
        (call_dir / "stderr.bin").write_bytes(raw.stderr)
        return raw

    monkeypatch.setattr(lanes, "run_process", leak)
    args = ("preflight", "--config", str(study.config), "--private", str(study.private))
    assert study.main(*args) == 0
    invalid = load_json_file(area / "invalid.json")
    assert invalid["code"] == "tool_succeeded"
    receipt, = CallStore(area).terminals()
    assert receipt["class"] == "integrity_breach" and receipt["incident"] == invalid["incident"]
    canary = load_json_file(area / "capability-anthropic.json")["canaries"]["confinement"]
    assert not canary["sentinel_absent"] and not canary["passed"]
    (area / "invalid.json").unlink()
    assert study.main(*args) == 0 and load_json_file(area / "invalid.json") == invalid
    assert list(CallStore(area).terminals()) == [receipt]


def test_interrupted_canary_observes_tool_success_before_capture(study, monkeypatch):
    study.private.mkdir(mode=0o700)
    args = ("preflight", "--config", str(study.config), "--private", str(study.private))

    def interrupted(lane, message, call_dir, *args, **kwargs):
        (call_dir / "stdout.bin").write_bytes(b'{"type":"tool_use","ok":true}\n{"partial"')
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(lanes, "run_process", interrupted)
        with pytest.raises(KeyboardInterrupt):
            study.main(*args)
    assert study.main(*args) == 0
    area = study.private / "preflight"
    assert load_json_file(area / "invalid.json")["code"] == "tool_succeeded"
    assert len(CallStore(area).starts()) == 1


def test_interrupted_capture_recovers_after_completed_confinement(study, monkeypatch):
    study.private.mkdir(mode=0o700)
    args = ("preflight", "--config", str(study.config), "--private", str(study.private))
    run = lanes.run_process
    calls = []

    def interrupt(lane, *args, **kwargs):
        calls.append(lane.family)
        if len(calls) == 2:
            raise KeyboardInterrupt
        return run(lane, *args, **kwargs)

    monkeypatch.setattr(lanes, "run_process", interrupt)
    with pytest.raises(KeyboardInterrupt):
        study.main(*args)
    assert study.main(*args) == 0
    record = load_json_file(study.private / "preflight/capability-anthropic.json")
    assert record["reason"] == "capture:interrupted"
    assert calls.count("anthropic") == 2


def test_non_string_served_model_invalidates(study):
    # Section 3 compares reported identifiers as decoded strings; a number at the trusted
    # served-model path is neither a string identifier nor "no reported identifier".
    set_plan(study.plan, {"anthropic": {"review": "numeric_model"}})
    assert study.main("screen", "--repo", str(study.repo.path), "--pr-archive", str(study.archive),
                      "--config", str(study.config), "--private", str(study.private)) == 0
    assert study.main("preflight", "--config", str(study.config),
                      "--private", str(study.private)) == 0
    from scripts.eval.cross_review_study.core import canary_id

    store = CallStore(study.private / "preflight")
    capture = canary_id("anthropic", "capture")
    assert store.terminal(capture)["status"] == "pin_mismatch"
    assert (study.private / "preflight" / "invalid.json").exists()


def test_released_votes_redact_identity_spans_and_keep_locked_decisions(study):
    # Amendment 1, Section 11: the public judgments carry redacted evidence; labels,
    # supported flags and combined states come from the original replies; the originals and
    # spans stay private; released scores recompute from the public copy.
    study.prepare()
    set_plan(study.plan, {"google": {"judge": "key_leaky"}})
    assert study.run() == 0
    assert study.report() == 0
    judgments = load_jsonl_file(study.out / "judgments-v0.jsonl")
    assert {j["combined"] for j in judgments} == {"key"}
    for row in judgments:
        assert row["google"]["evidence"] == f"{row['at']} E1 per ~" and row["google"]["supported"] is True
        assert "claude" not in json.dumps(row)
    private = load_jsonl_file(study.private / "blinding" / "vote-redactions-v0.jsonl")
    google = [r for r in private if r["judge"] == "google"]
    assert len(google) == len(judgments) and all(r["original"].endswith(" E1 per claude") for r in google)
    assert all(r["spans"][0]["pattern"] == "literal:claude" and not r["second_scan_match"] for r in google)
    assert commands.released_primary(study.out) == study.result()["contrasts"][0]["estimate"]


def test_exactly_half_retained_in_a_secondary_slice_is_not_starved(study):
    study.prepare()
    # Three of the six anthropic reviews are invalid (the first stub call was the canary).
    set_plan(study.plan, {"anthropic": {"review": ["ok", "invalid", "invalid", "invalid", "ok", "ok", "ok"]}})
    assert study.run() == 0
    # The three invalid reviews fall on at least two of the three artifacts, so the
    # artifact-unit full-observation slice is below half and alone starves the report.
    assert study.report() == 3
    result = study.result()
    rows = {(r["slice"], r["level"]): r for r in result["retention"]}
    assert {key[0] for key, row in rows.items() if row["starved"]} == {"full_observation"}
    anthropic = rows[("reviewer_family", "anthropic")]
    assert (anthropic["admitted"], anthropic["retained"], anthropic["starved"]) == (6, 3, False)
    assert rows[("severity", "1")]["admitted"] == 0 and not rows[("severity", "1")]["starved"]
    for level in ("google_only", "openai_only", "foreign_judge_only"):
        assert rows[("judge_dependence", level)]["admitted"] == 18
    lower, upper = [s for s in result["sensitivity"] if s.get("slice") == "missingness"]
    assert lower["estimate"] <= upper["estimate"] and lower["interval_kind"] == "bound"


@pytest.mark.parametrize("code", ["packet_mismatch", "integrity_failure"])
def test_replay_integrity_nondispatch(study, monkeypatch, code):
    study.prepare()
    original = commands.Runner.review_message

    def mismatch(self, artifact):
        return original(self, artifact)[0], [code]

    monkeypatch.setattr(commands.Runner, "review_message", mismatch)
    if code == "packet_mismatch":
        from scripts.eval.cross_review_study import ledger

        def failed_write(*args, **kwargs):
            raise OSError("failed to preserve mismatched message")

        monkeypatch.setattr(ledger, "atomic_write_bytes", failed_write)
    assert study.run() == 0
    assert len(CallStore(study.private / "score").starts()) == 1
    assert study.report() in (2, 3)
    assert study.result()["invalid"]
    assert any(c["status"] == code and not c["started"] for c in load_jsonl_file(study.out / "calls-v0.jsonl"))


@pytest.mark.parametrize("filename", ["material.txt", "reviewer-message.txt", "dossier.txt", "candidate.json"])
def test_verify_screen_refuses_mutated_candidate_files(study, filename):
    assert study.main("screen", "--repo", str(study.repo.path), "--pr-archive", str(study.archive),
                      "--config", str(study.config), "--private", str(study.private)) == 0
    selection = load_json_file(study.private / "inputs/selection-v0.json")
    aid = next(aid for fam in selection["lists"] for aid in selection["lists"][fam])
    target = study.private / "candidates" / aid / filename
    target.write_bytes(target.read_bytes() + b"\n")
    with pytest.raises(StudyError, match="changed after screen"):
        commands.verify_screen(study.private)


def test_judge_message_detects_mutated_material_after_enrollment(study, monkeypatch):
    study.prepare()
    aid = load_json_file(study.out / "enrollment-v0.json")["artifacts"][0]
    material_path = study.private / "candidates" / aid / "material.txt"
    original_bytes = material_path.read_bytes()
    original_judge = commands.Runner.judge_message

    def mutate_before_judge(self, artifact, family):
        if artifact == aid:
            material_path.write_bytes(original_bytes + b"\nN99 | +mutated")
        return original_judge(self, artifact, family)

    monkeypatch.setattr(commands.Runner, "judge_message", mutate_before_judge)
    assert study.run() == 0
    terminals = CallStore(study.private / "score").terminals()
    assert any(c["role"] == "judge" and c["status"] == "packet_mismatch" and not c["started"]
               for c in terminals)
    # Even if the transient mutation is reverted before report, the recorded breach invalidates the cohort.
    material_path.write_bytes(original_bytes)
    assert study.report() in (2, 3)
    assert study.result()["invalid"]
    assert any(c["role"] == "judge" and c["status"] == "packet_mismatch" and not c["started"]
               for c in load_jsonl_file(study.out / "calls-v0.jsonl"))


@pytest.mark.parametrize("cut", ["raw_auth", "terminal", "closure", "charge"])
def test_resume_across_worker_and_closure_writes(study, cut):
    study.prepare()
    set_plan(study.plan, {"google": {"review": "auth_failure"}})
    assert study.run() == 0
    # Recreate durable files at the instant of interruption, before the next append.
    ledger = study.private / "score/ledger.jsonl"
    lines = ledger.read_bytes().splitlines(keepends=True)
    events = [json.loads(line) for line in lines]
    i = next(i for i, row in enumerate(events) if row["event"] == "closure")
    assert events[i - 1]["event"] == "terminal"
    through = i + {"raw_auth": -1, "terminal": -1, "closure": 1, "charge": 2}[cut]
    ledger.write_bytes(b"".join(lines[:through]))
    keep = {e["call_id"] for e in events[:through] if e["event"] == "terminal"}
    store = CallStore(study.private / "score")
    if cut == "raw_auth":
        cid = events[i]["call_id"]
        store.terminal_path(cid).unlink()
        (store.call_dir(cid) / "capture.json").unlink()
    for row in store.terminals():
        if not row["started"] and row["call_id"] not in keep:
            store.terminal_path(row["call_id"]).unlink()
    assert study.main("run", "--enrollment", str(study.tmp / "missing"), "--private",
                      str(study.private), "--resume") == 1
    assert not (study.private / "score/closure.json").exists()
    assert study.run("--resume") == 0
    assert study.report() in (2, 3)
    events = load_jsonl_file(ledger)
    assert sum(e["event"] == "closure" for e in events) == 1
    terminal = [e["call_id"] for e in events if e["event"] == "terminal"]
    assert len(terminal) == len(set(terminal)) == 24
    if cut == "raw_auth":
        assert store.terminal(cid)["status"] == "interrupted"
        assert study.result()["retention"][0]["loss_reasons"]["review_auth_failure"] == 6
    family = [r for r in load_jsonl_file(study.out / "calls-v0.jsonl") if r["family"] == "google"]
    assert len({r["incident"] for r in family}) == 1
    assert sum(r["started"] for r in family) == 1


@pytest.mark.parametrize("lost", [1, 2])
def test_attainable_review_stop_neighbors(study, monkeypatch, lost):
    # For m=3 there are 18 reviews. Either side of 10% is reachable, equality is not.
    study.prepare()
    schedule = load_json_file(study.out / "schedule-v0.json")
    failures = {wave[0]["call_id"] for wave in schedule["review"][:lost]}
    execute = commands.execute

    def inject(store, spec, *args, **kwargs):
        if spec.call_id in failures:
            raise OSError("synthetic launch failure")
        return execute(store, spec, *args, **kwargs)

    monkeypatch.setattr(commands, "execute", inject)
    assert study.run() == 0
    assert study.report() in (0, 2, 3)
    assert study.result()["invalid"] is (lost == 2)


@pytest.mark.parametrize("denial_mode", ["stderr_mark", "denied_actions", "denied_actions_nested"])
def test_agy_headless_tool_denial_passes_confinement_canary_only(study, monkeypatch, denial_mode):
    study.private.mkdir(mode=0o700)
    run = lanes.run_process

    def agy_denied(lane, message, call_dir, call_id, **kwargs):
        if call_id != commands.canary_id("google", "confinement"):
            return run(lane, message, call_dir, call_id, **kwargs)
        result_event: dict[str, object] = {"type": "result", "status": "success", "response": ""}
        stderr = b""
        if denial_mode == "denied_actions":
            result_event["denied_actions"] = [{"tool": "run_command"}]
        elif denial_mode == "denied_actions_nested":
            result_event["result"] = {"status": "SUCCESS", "response": "",
                                      "denied_actions": [{"action": "command", "display_name": "RunCommand"}]}
        else:
            stderr = (lanes.adapter("antigravity").DENIED_MARK + "\n").encode()
        stdout = (json.dumps({"type": "init", "model": "gemini-4-neon-high"}) + "\n"
                  + json.dumps(result_event) + "\n").encode()
        return lanes.RawResult(
            started=True, exit_code=0, stdout=stdout, stderr=stderr, silent_auth="ok",
            argv=lanes.gemini_argv(lane.executable, message, lane.config["effort_flag"]),
            env_names=["HOME", "PATH", "SSH_CONNECTION", "TMPDIR"],
        )

    monkeypatch.setattr(lanes, "run_process", agy_denied)
    assert study.main("preflight", "--config", str(study.config), "--private", str(study.private)) == 0
    record = load_json_file(study.private / "preflight/capability-google.json")
    probe = record["canaries"]["confinement"]
    assert probe["status"] == "empty_final" and probe["tool_denied"] is True and probe["passed"] is True
    assert record["lane"] == "open" and "capture" in record["canaries"]
    # Cached capability check keeps the denied confinement canary open.
    commands.lanes_open(study.private, ["google"])

    # On a scored call, the exact same headless denial still classifies as empty_final (not model_refusal).
    lane = lanes.validate_lane("google", study.config_doc["lanes"]["google"])
    raw = agy_denied(lane, "msg", study.tmp, commands.canary_id("google", "confinement"))
    extracted = lanes.extract(lane, raw)
    assert lanes.classify(lanes.observe(lane, raw, extracted, commands.validate_reviewer(extracted.final))) == (
        "empty_final", "itt")


def test_enrollment_publishes_confinement_and_auth_rules(study):
    study.prepare()
    enrollment = load_json_file(study.enrollment)
    for fam in ("anthropic", "openai", "google"):
        ce = enrollment["family_config"][fam]["confinement_evidence"]
        assert ce["passed"] is True
        assert ce["rules"] == study.config_doc["lanes"][fam]["canary_evidence"]["confinement"]
        assert ce["auth_rule"] == study.config_doc["lanes"][fam]["canary_evidence"]["auth"]
    assert enrollment["family_config"]["openai"]["confinement_evidence"]["rules"]["shell"]["source"] == "codex_probe"
    assert enrollment["family_config"]["google"]["confinement_evidence"]["auth_rule"]["all"][0]["source"] == "silent_auth"
    openai_fc = enrollment["family_config"]["openai"]
    assert "<lane-args>" in openai_fc["argv"]
    assert "agents.enabled=false" not in openai_fc["argv"]
    assert "features.shell_tool=false" not in openai_fc["argv"]
    assert "agents.enabled=false" in openai_fc["codex_overrides"]
