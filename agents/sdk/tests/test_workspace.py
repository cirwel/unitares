import json
import os
import shutil
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from unitares_sdk.workspace import RECORD, Brief, Workspace

pytestmark = pytest.mark.skipif(os.name != "posix", reason="POSIX local handoffs")


@pytest.fixture
def brief(tmp_path):
    (tmp_path / "plans").mkdir()
    (tmp_path / "plans/menu").write_text("tea")
    (tmp_path / "budget").write_text("10")
    return Brief(
        goal="Plan lunch",
        progress="Picked tea",
        decisions=["Tea fits budget"],
        questions=["How many guests?"],
        next_action="Confirm guests",
        sources=["plans/menu", "budget"],
    )


def test_portable_cli(tmp_path, brief):
    def run(root, *args, data=None):
        return subprocess.run(
            # Isolate from the project even when testing an uninstalled checkout.
            [
                sys.executable,
                "-I",
                "-c",
                "import sys,runpy;sys.path.insert(0,sys.argv.pop(1));"
                "runpy.run_module('unitares_sdk.workspace',run_name='__main__',alter_sys=True)",
                str(Path(__file__).resolve().parents[1] / "src"),
                str(root),
                *args,
            ],
            input=data,
            text=True,
            capture_output=True,
            cwd=root,
        )

    (tmp_path / "json.py").write_text("raise AssertionError('imported project code')")
    missing = run(tmp_path, "resume", "--json")
    assert missing.returncode == 3
    assert json.loads(missing.stdout) == {"status": "no_record"}
    (tmp_path / RECORD).write_text("invalid")
    assert run(tmp_path, "resume", "--json").returncode == 2
    (tmp_path / RECORD).unlink()
    saved = run(tmp_path, "save", data=brief.model_dump_json())
    assert saved.returncode == 0, saved.stderr
    assert str(tmp_path) not in (tmp_path / RECORD).read_text()
    assert (tmp_path / RECORD).stat().st_mode & 0o077 == 0
    copy = tmp_path / "copy"
    shutil.copytree(tmp_path, copy, ignore=shutil.ignore_patterns("copy"))
    resumed = run(copy, "resume")
    assert resumed.returncode == 0
    assert "How many guests?" in resumed.stdout
    before = (copy / RECORD).read_bytes()
    refused = run(copy, "save", data=brief.model_dump_json())
    assert refused.returncode == 2
    assert "revision conflict" in refused.stderr
    assert (copy / RECORD).read_bytes() == before
    (copy / "budget").write_text("12")
    (copy / "plans/menu").unlink()
    stale = run(copy, "resume", "--json")
    assert stale.returncode == 1
    result = json.loads(stale.stdout)
    assert result["needs_review"]
    assert result["checks"] == {"plans/menu": "missing", "budget": "changed"}
    assert run(copy, "resume").stdout.startswith("REVIEW")
    assert run(copy, "resume", "--json").stdout == stale.stdout
    (copy / "plans/menu").write_text("coffee")
    brief.progress = "Picked coffee"
    brief.decisions = ["Switched to coffee"]
    assert (
        run(
            copy,
            "save",
            "--expected",
            saved.stdout.strip(),
            data=brief.model_dump_json(),
        ).returncode
        == 0
    )
    assert "Switched to coffee" in run(copy, "resume").stdout


@pytest.mark.parametrize(
    "sources",
    [
        [],
        [""],
        ["../secret"],
        ["/etc/passwd"],
        ["./a"],
        ["a//b"],
        [RECORD],
        ["a", "a"],
        ["a\n"],
    ],
)
def test_invalid_sources(brief, sources):
    with pytest.raises(ValueError):
        Brief(**{**brief.model_dump(), "sources": sources})


def test_unavailable_and_failed_update(tmp_path, brief):
    workspace = Workspace(tmp_path)
    first = workspace.save(brief)
    (tmp_path / "plans").rename(tmp_path / "old")
    (tmp_path / "plans").symlink_to("old")
    (tmp_path / "budget").unlink()
    os.mkfifo(tmp_path / "budget")
    report = workspace.resume()
    assert set(report.checks.values()) == {"unavailable"}
    with pytest.raises(OSError):
        workspace.save(brief, expected=first.revision)
    assert workspace.resume().snapshot == first


def test_invalid_record(tmp_path, brief):
    workspace = Workspace(tmp_path)
    snapshot = workspace.save(brief)
    snapshot.hashes.clear()
    (tmp_path / RECORD).write_text(snapshot.model_dump_json())
    with pytest.raises(ValueError):
        workspace.resume()
    with pytest.raises(ValueError):
        workspace.save(brief, expected=snapshot.revision)


def test_concurrent_writers(tmp_path, brief):
    workspace = Workspace(tmp_path)
    first = workspace.save(brief)

    def replace(_):
        try:
            return workspace.save(brief, expected=first.revision)
        except ValueError as exc:
            assert "conflict" in str(exc)
            return None

    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(replace, range(2)))
    assert results.count(None) == 1
    assert workspace.resume().snapshot in results


def test_no_terminal_controls(brief):
    with pytest.raises(ValueError):
        Brief(**{**brief.model_dump(), "progress": "fake\x1b[2Jclear"})


def test_resume_rejects_concurrent_replacement(tmp_path, brief, monkeypatch):
    from unitares_sdk import workspace as module

    project = Workspace(tmp_path)
    original = project.save(brief)
    digest = module._digest

    def interleave(root, name):
        monkeypatch.setattr(module, "_digest", digest)
        brief.next_action = "Check the venue first"
        project.save(brief, expected=original.revision)
        return digest(root, name)

    monkeypatch.setattr(module, "_digest", interleave)
    with pytest.raises(ValueError, match="replaced"):
        project.resume()


def test_oversize_preserves_original(tmp_path, brief, monkeypatch):
    from unitares_sdk import workspace as module

    project = Workspace(tmp_path)
    first = project.save(brief)
    monkeypatch.setattr(module, "MAX_BYTES", (tmp_path / RECORD).stat().st_size)
    brief.goal = "a" * 2000
    with pytest.raises(ValueError, match="oversized"):
        project.save(brief, expected=first.revision)
    assert project.resume().snapshot == first


def test_detect_path_replaced_during_read(tmp_path, brief, monkeypatch):
    import hashlib

    workspace = Workspace(tmp_path)
    workspace.save(brief)
    original = hashlib.file_digest

    def replace_during_read(stream, algorithm):
        replacement = tmp_path / "new-menu"
        replacement.write_text("pie")
        replacement.replace(tmp_path / "plans/menu")
        return original(stream, algorithm)

    monkeypatch.setattr(hashlib, "file_digest", replace_during_read)
    report = workspace.resume()
    assert report.needs_review
    assert report.checks["plans/menu"] == "unavailable"
    with pytest.raises(ValueError, match="source changed"):
        workspace.save(brief, expected=report.snapshot.revision)


def test_syncs_data_before_replacement_then_directory(tmp_path, brief, monkeypatch):
    import stat

    calls = []

    def sync(fd):
        calls.append((stat.S_ISDIR(os.fstat(fd).st_mode), (tmp_path / RECORD).exists()))

    monkeypatch.setattr(os, "fsync", sync)
    Workspace(tmp_path).save(brief)
    assert calls == [(False, False), (True, True)]


def test_failed_replace_leaves_no_temp(tmp_path, brief, monkeypatch):
    workspace = Workspace(tmp_path)
    saved = workspace.save(brief)
    original = set(tmp_path.iterdir())

    def fail(*args):
        raise OSError("cannot replace")

    monkeypatch.setattr(os, "replace", fail)
    with pytest.raises(OSError, match="cannot replace"):
        workspace.save(brief, expected=saved.revision)
    assert set(tmp_path.iterdir()) == original
    assert workspace.resume().snapshot == saved


def test_cli_input_size_bound(tmp_path, brief, monkeypatch, capsys):
    from io import BytesIO
    from types import SimpleNamespace
    from unitares_sdk import workspace

    data = BytesIO(brief.model_dump_json().encode() + b" " * 4096)
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(buffer=data))
    monkeypatch.setattr(sys, "argv", ["workspace", str(tmp_path), "save"])
    monkeypatch.setattr(workspace, "MAX_BYTES", 2048)
    assert workspace.main() == 2
    assert data.tell() == 2049
    assert "oversized" in capsys.readouterr().err
    assert not (tmp_path / RECORD).exists()


@pytest.mark.parametrize("fail_directory", [True, False])
def test_sync_failure_reports_publication(tmp_path, brief, monkeypatch, fail_directory):
    import stat

    def sync(fd):
        if stat.S_ISDIR(os.fstat(fd).st_mode) == fail_directory:
            raise OSError("sync error")

    monkeypatch.setattr(os, "fsync", sync)
    project = Workspace(tmp_path)
    message = "brief replaced" if fail_directory else "sync error"
    with pytest.raises(OSError, match=message):
        project.save(brief)
    assert (tmp_path / RECORD).exists() == fail_directory
    assert not list(tmp_path.glob(RECORD + ".*"))
