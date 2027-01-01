import json
import os
import sys
from concurrent.futures import ThreadPoolExecutor

import pytest

from unitares_sdk import studies
from unitares_sdk.workspace import Brief, Workspace

pytestmark = pytest.mark.skipif(os.name != "posix", reason="POSIX workspaces")


def test_offline_brief_and_attempts(tmp_path):
    report = tmp_path / "result"
    (tmp_path / "plan").write_text("plan")
    brief = Brief(
        goal="Compare", progress="Ready", next_action="Read", sources=["plan"]
    )
    Workspace(tmp_path).save(brief)
    assert not studies.overview(tmp_path)["needs_review"]
    with studies.track(tmp_path, "trial", "result") as run:
        assert studies.overview(tmp_path)["needs_review"]
        report.write_text("original")
    row = studies.overview(tmp_path)
    assert row["brief"]["snapshot"]["brief"]["goal"] == "Compare"
    assert row["runs"][0]["id"] == str(run.id)
    assert not row["needs_review"]
    for state in ("changed", "missing", "unavailable"):
        if state == "changed":
            report.write_text("other")
        elif state == "missing":
            report.unlink()
        else:
            os.mkfifo(report)
        row = studies.overview(tmp_path)
        assert row["needs_review"]
        assert row["runs"][0]["checks"]["result"] == state


@pytest.mark.parametrize(
    "err,outcome", [(RuntimeError, "failed"), (KeyboardInterrupt, "interrupted")]
)
def test_retry_preserves_attempt(tmp_path, err, outcome):
    with pytest.raises(err):
        with studies.track(tmp_path, "test", "out") as first:
            raise err()
    second = studies.start(tmp_path, "test")
    assert first.id != second.id
    assert {r["outcome"] for r in studies.overview(tmp_path)["runs"]} == {None, outcome}
    with pytest.raises(ValueError):
        studies.finish(tmp_path, first.id, "failed")


@pytest.mark.parametrize(
    "paths", [(), ("../other",), ("/other",), ("missing",), ("link",), ("out", "out")]
)
def test_invalid_evidence_preserves_open(tmp_path, paths):
    (tmp_path / "out").write_text("ok")
    (tmp_path / "link").symlink_to("out")
    run = studies.start(tmp_path, "demo")
    with pytest.raises((ValueError, OSError)):
        studies.finish(tmp_path, run.id, "completed", *paths)
    assert studies.overview(tmp_path)["runs"][0]["outcome"] is None


def test_refuse_symlink_folder(tmp_path):
    other = tmp_path / "other"
    other.mkdir()
    (tmp_path / studies.RUNS).symlink_to(other)
    with pytest.raises(OSError):
        studies.start(tmp_path, "demo")
    with pytest.raises(OSError):
        studies.overview(tmp_path)
    assert not list(other.iterdir())


def test_one_finish_wins(tmp_path):
    run = studies.start(tmp_path, "trial")

    def close(status):
        try:
            return studies.finish(tmp_path, run.id, status).outcome
        except ValueError:
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(close, ("failed", "interrupted")))
    assert results.count(None) == 1
    assert studies.overview(tmp_path)["runs"][0]["outcome"] in results


def test_cli_multiple_roots(tmp_path, monkeypatch, capsys):
    def cli(*args):
        monkeypatch.setattr(sys, "argv", ["studies", *map(str, args)])
        code = studies.main()
        return code, capsys.readouterr().out

    other = tmp_path / "other"
    other.mkdir()
    assert cli("show", tmp_path)[0] == 1
    code, value = cli("start", tmp_path, "trial", "--json")
    assert code == 0
    uid = json.loads(value)["id"]
    assert cli("finish", tmp_path, uid, "completed")[0] == 2
    (tmp_path / "output").write_text("ok")
    assert cli("finish", tmp_path, uid, "completed", "output")[0] == 0
    code, text = cli("show", tmp_path)
    assert code == 0 and "unchanged output" in text
    (other / ".unitares-brief.json").write_text("invalid")
    code, data = cli("show", tmp_path, str(tmp_path) + "/.", other, "--json")
    assert code == 2
    good, bad = json.loads(data)
    assert not good["needs_review"] and bad["error"]
    (tmp_path / studies.RUNS / f"{uid}.json").write_text("{}")
    assert cli("show", tmp_path)[0] == 2


def test_track_rejects_leftovers_and_preserves_runner_error(tmp_path, monkeypatch):
    (tmp_path / "result").write_text("old")
    with pytest.raises(ValueError, match="fresh"):
        with studies.track(tmp_path, "sample", "result"):
            pytest.fail("runner should not start")

    def fail(*args):
        raise OSError()

    monkeypatch.setattr(studies, "finish", fail)
    with pytest.raises(RuntimeError, match="runner") as exc:
        with studies.track(tmp_path, "sample", "new"):
            raise RuntimeError("runner")
    assert "Recording failed" in exc.value.__notes__[0]


def test_disappearing_brief(tmp_path, monkeypatch):
    (tmp_path / ".unitares-brief.json").touch()

    def vanish(*args, **kwargs):
        raise FileNotFoundError()

    monkeypatch.setattr(studies.Workspace, "resume", vanish)
    with pytest.raises(FileNotFoundError):
        studies.overview(tmp_path)


def test_runner_returning_without_output_records_failure(tmp_path):
    with pytest.raises(FileNotFoundError):
        with studies.track(tmp_path, "sample", "missing"):
            pass
    row = studies.overview(tmp_path)
    assert row["runs"][0]["outcome"] == "failed"
    assert row["needs_review"]
