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


PR = "https://github.com/cirwel/unitares/pull/3819"
OTHER = "https://github.com/cirwel/unitares/pull/3778"
SHA = "a" * 40


def pull_json(number=3819, state="open", merged=False, draft=False, sha=SHA):
    return {
        "number": number,
        "state": state,
        "merged": merged,
        "draft": draft,
        "head": {"sha": sha, "ref": "topic"},
        "title": "Ignored",
    }


@pytest.fixture
def github(monkeypatch):
    """Answer pull request reads from a table and record each request."""
    from types import SimpleNamespace

    import httpx

    from unitares_sdk import workspace as module

    fake = SimpleNamespace(pulls={}, seen=[])

    def handler(request):
        fake.seen.append(request)
        answer = fake.pulls.get(int(request.url.path.rsplit("/", 1)[1]))
        if isinstance(answer, Exception):
            raise answer
        if isinstance(answer, httpx.Response):
            return answer
        return httpx.Response(200, json=answer) if answer else httpx.Response(404)

    monkeypatch.setattr(module, "_TRANSPORT", httpx.MockTransport(handler))
    return fake


@pytest.fixture
def tracked(tmp_path, brief, github):
    github.pulls[3819] = pull_json()
    brief.pull_requests = [PR]
    project = Workspace(tmp_path)
    return project, project.save(brief)


def test_merged_pull_request_needs_review(tmp_path, github, tracked):
    project, saved = tracked
    record = json.loads((tmp_path / RECORD).read_text())
    assert record["version"] == 2
    assert record["pulls"] == {PR: {"state": "open", "draft": False, "head": SHA}}
    assert not project.resume().needs_review
    request = github.seen[0]
    assert str(request.url) == "https://api.github.com/repos/cirwel/unitares/pulls/3819"
    github.pulls[3819] = pull_json(state="closed", merged=True)
    report = project.resume()
    assert report.needs_review
    assert report.pulls[PR].status == "changed"
    assert report.pulls[PR].now.state == "merged"
    assert f"[changed] {PR} open at aaaaaaaaaaaa -> merged at aaaaaaaaaaaa" in (
        report.render()
    )
    assert project.resume().snapshot == saved


@pytest.mark.parametrize(
    "now",
    [pull_json(sha="b" * 40), pull_json(draft=True), pull_json(state="closed")],
)
def test_push_draft_or_close_needs_review(github, tracked, now):
    project, _ = tracked
    github.pulls[3819] = now
    assert project.resume().pulls[PR].status == "changed"


def _responses():
    import httpx

    moved = "https://api.github.com/repositories/1/pulls/3819"
    return [
        (httpx.Response(301, headers={"location": moved}), "moved"),
        (httpx.Response(404), "not_found"),
        (httpx.Response(403, headers={"x-ratelimit-remaining": "0"}), "rate_limited"),
        (httpx.Response(429), "rate_limited"),
        (httpx.Response(500), "bad_response"),
        (httpx.Response(200, content=b"not json"), "bad_response"),
        (httpx.Response(200, json=pull_json(number=1)), "bad_response"),
        (httpx.Response(200, json=pull_json(merged="yes")), "bad_response"),
        (httpx.Response(200, json=pull_json(merged=True)), "bad_response"),
        (httpx.Response(200, json=pull_json(sha="xyz")), "bad_response"),
        (httpx.ConnectError("down"), "network"),
        (httpx.ReadTimeout("slow"), "timeout"),
    ]


@pytest.mark.parametrize("answer, reason", _responses())
def test_unreadable_pull_request_needs_review(github, tracked, answer, reason):
    from unitares_sdk.workspace import PullCheck

    project, _ = tracked
    github.pulls[3819] = answer
    report = project.resume()
    assert report.pulls[PR] == PullCheck(status="unavailable", reason=reason)
    assert report.needs_review


def test_pull_request_limits(github, tracked, monkeypatch):
    from unitares_sdk import workspace as module

    project, _ = tracked
    monkeypatch.setattr(module, "PULL_BYTES", 64)
    assert project.resume().pulls[PR].reason == "bad_response"
    monkeypatch.setattr(module, "PULL_BYTES", 2**20)
    monkeypatch.setattr(module, "PULL_SECONDS", 0)
    sent = len(github.seen)
    assert project.resume().pulls[PR].reason == "timeout"
    assert project.resume(offline=True).pulls[PR].reason == "offline"
    assert len(github.seen) == sent


def test_no_credentials_or_redirects(tmp_path, github, tracked, monkeypatch):
    import httpx

    netrc = tmp_path / "netrc"
    netrc.write_text("machine api.github.com login someone password secret\n")
    monkeypatch.setenv("NETRC", str(netrc))
    project, _ = tracked
    made = []
    real = httpx.Client

    def client(**kwargs):
        made.append(kwargs)
        return real(**kwargs)

    monkeypatch.setattr(httpx, "Client", client)
    assert not project.resume().needs_review
    assert made[0]["follow_redirects"] is False
    assert all("authorization" not in request.headers for request in github.seen)


@pytest.mark.parametrize("status, refused", [(404, True), (301, True), (429, False)])
def test_save_with_unreadable_pull_request(tmp_path, brief, github, status, refused):
    import httpx

    github.pulls[3819] = httpx.Response(status, headers={"location": PR})
    brief.pull_requests = [PR]
    project = Workspace(tmp_path)
    if refused:
        with pytest.raises(ValueError, match="cannot check"):
            project.save(brief)
        assert not (tmp_path / RECORD).exists()
        return
    saved = project.save(brief)
    assert saved.pulls == {PR: None}
    github.pulls[3819] = pull_json()
    report = project.resume()
    assert report.pulls[PR].status == "unverified"
    assert report.needs_review
    assert f"[unverified] {PR} unknown at save, now open at" in report.render()


def test_stale_save_sends_no_request(tmp_path, github, tracked, brief):
    project, _ = tracked
    sent = len(github.seen)
    with pytest.raises(ValueError, match="conflict"):
        project.save(brief)
    assert len(github.seen) == sent
    assert project.save(brief, expected=tracked[1].revision, offline=True).pulls == {
        PR: None
    }
    assert len(github.seen) == sent


def test_record_without_pull_requests_keeps_version_1(
    tmp_path, brief, capsys, monkeypatch
):
    from unitares_sdk import workspace

    Workspace(tmp_path).save(brief)
    record = json.loads((tmp_path / RECORD).read_text())
    assert record["version"] == 1
    assert set(record) == {"version", "revision", "saved_at", "brief", "hashes"}
    assert "pull_requests" not in record["brief"]
    monkeypatch.setattr(sys, "argv", ["workspace", str(tmp_path), "resume", "--json"])
    assert workspace.main() == 0
    out = json.loads(capsys.readouterr().out)
    assert set(out) == {"snapshot", "checks", "needs_review"}
    assert "pull_requests" not in out["snapshot"]["brief"]


def test_inconsistent_pull_records(tmp_path, github, tracked):
    project, _ = tracked
    record = json.loads((tmp_path / RECORD).read_text())
    (tmp_path / RECORD).write_text(json.dumps({**record, "version": 1}))
    with pytest.raises(ValueError, match="version 2"):
        project.resume()
    (tmp_path / RECORD).write_text(json.dumps({**record, "pulls": {}}))
    with pytest.raises(ValueError, match="incomplete"):
        project.resume()


@pytest.mark.parametrize(
    "urls",
    [
        ["http://github.com/a/b/pull/1"],
        ["https://github.com/a/b/pull/0"],
        ["https://github.com/a/b/pull/01"],
        ["https://github.com/a/b/pulls/1"],
        ["https://github.com/a/b/issues/1"],
        ["https://github.com/a/../pull/1"],
        ["https://github.com/a/./pull/1"],
        ["https://github.com/-a/b/pull/1"],
        ["https://github.com/a--b/c/pull/1"],
        ["https://github.com/" + "a" * 40 + "/b/pull/1"],
        ["https://github.com/a/b/pull/1/"],
        ["https://github.com/a/b/pull/1?x=1"],
        ["https://github.com/a/b/pull/1#c"],
        ["https://github.com.evil/a/b/pull/1"],
        ["https://api.github.com/a/b/pull/1"],
        [PR, PR.replace("cirwel", "Cirwel")],
        [f"https://github.com/a/b/pull/{n}" for n in range(1, 10)],
    ],
)
def test_invalid_pull_requests(brief, urls):
    with pytest.raises(ValueError):
        Brief(**{**brief.model_dump(), "pull_requests": urls})


def test_cli_reports_pull_requests(tmp_path, brief, github, monkeypatch, capsys):
    from io import BytesIO
    from types import SimpleNamespace

    import httpx

    from unitares_sdk import workspace

    def run(*args, data=b""):
        monkeypatch.setattr(sys, "stdin", SimpleNamespace(buffer=BytesIO(data)))
        monkeypatch.setattr(sys, "argv", ["workspace", str(tmp_path), *args])
        code = workspace.main()
        return code, capsys.readouterr()

    github.pulls[3819] = httpx.Response(429)
    brief.pull_requests = [PR]
    brief.next_action = f"Follow {PR} and {OTHER}."
    code, out = run("save", data=brief.model_dump_json().encode())
    assert code == 0
    assert f"Saved {PR} as unknown" in out.err
    assert f"Not checked: {OTHER}" in out.err
    assert f"Not checked: {PR}" not in out.err
    github.pulls[3819] = pull_json(state="closed", merged=True)
    code, out = run("resume", "--json")
    assert code == 1
    result = json.loads(out.out)
    assert result["pulls"][PR]["status"] == "unverified"
    assert result["pulls"][PR]["now"]["state"] == "merged"
    assert result["snapshot"]["pulls"] == {PR: None}
    code, out = run("resume", "--offline")
    assert code == 1
    assert "not checked, offline" in out.out


def test_save_rechecks_revision_under_lock(
    tmp_path, github, tracked, brief, monkeypatch
):
    from unitares_sdk import workspace as module

    project, first = tracked
    read = module._read_pulls

    def competing_save(urls, **kwargs):
        monkeypatch.setattr(module, "_read_pulls", read)
        brief.next_action = "Saved by another writer"
        project.save(brief, expected=first.revision)
        return read(urls, **kwargs)

    monkeypatch.setattr(module, "_read_pulls", competing_save)
    brief.pull_requests = [PR]
    with pytest.raises(ValueError, match="conflict"):
        project.save(brief, expected=first.revision)
    assert project.resume().snapshot.brief.next_action == "Saved by another writer"


def test_deadline_stops_a_slow_body(github, tracked, monkeypatch):
    from types import SimpleNamespace

    import httpx

    from unitares_sdk import workspace as module

    project, _ = tracked
    clock = iter(range(0, 1000, 20))
    monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=lambda: next(clock)))
    body = json.dumps(pull_json()).encode()
    github.pulls[3819] = httpx.Response(200, content=iter([body[:10], body[10:]]))
    assert project.resume().pulls[PR].reason == "timeout"


def test_unusable_proxy_settings(tmp_path, github, tracked, monkeypatch, capsys):
    import httpx

    from unitares_sdk import workspace as module

    project, _ = tracked
    # A real malformed proxy URL, read from the environment by httpx itself.
    monkeypatch.setattr(module, "_TRANSPORT", None)
    monkeypatch.setenv("HTTPS_PROXY", "http://:badport")
    assert project.resume().pulls[PR].reason == "proxy"
    monkeypatch.delenv("HTTPS_PROXY")
    bundle = tmp_path / "bad.pem"
    bundle.write_text("not a certificate\n")
    monkeypatch.setenv("SSL_CERT_FILE", str(bundle))
    assert project.resume().pulls[PR].reason == "certificates"
    monkeypatch.delenv("SSL_CERT_FILE")

    def socks_without_socksio(**kwargs):
        raise ImportError(
            "Using SOCKS proxy, but the 'socksio' package is not installed"
        )

    monkeypatch.setattr(httpx, "Client", socks_without_socksio)
    monkeypatch.setattr(sys, "argv", ["workspace", str(tmp_path), "resume", "--json"])
    assert module.main() == 1
    assert json.loads(capsys.readouterr().out)["pulls"][PR]["reason"] == "proxy"
