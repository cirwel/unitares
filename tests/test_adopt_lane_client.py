"""The adopt.codex launch profile's client (adopt_lane_client.py).

Runs the client against a stand-in CLI in a layout like the broker's: a bare
mirror, a run directory, and in it a standalone repository whose one
alternate is the mirror. The command line, the checks on the request, the
environment, the shims, the bundle and the result file are exercised on real
child processes. No network and no model.
"""

from __future__ import annotations

import io
import json
import os
import re
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from src.mcp_handlers.support import adopt_lane_client as client

CLIENT = Path(client.__file__).resolve()
BRIEF = "Finish the pull request.\n"

# The stand-in for codex. It steers itself by behavior.json beside it and
# leaves what it was given in report.json. ``sandbox`` is the client's probes
# and its bundle command: all are logged. The stand-in confines nothing
# itself, so it plays the profile for the probes: a write is refused unless
# it is in repo/, and a read of the client's canary is refused (``confines``
# false lets everything through; ``reads`` "open" lets every read through, a
# sandbox that restricts writes only). ``exec`` is the
# model: it reads the prompt on standard input and writes its final message
# where --output-last-message says.
STUB = """
import json, os, subprocess, sys, time
here = os.path.dirname(os.path.abspath(__file__))
behavior = json.load(open(os.path.join(here, "behavior.json")))
args = sys.argv[1:]

def real_git():
    # The first git on PATH that is not the client's shim, wherever the shim
    # directory sits on PATH (or whether it is there at all).
    for d in os.environ.get("PATH", "").split(os.pathsep):
        candidate = os.path.join(d, "git")
        if os.access(candidate, os.X_OK):
            with open(candidate, "rb") as handle:
                if b"adopt lane" not in handle.read(400):
                    return candidate
    raise SystemExit("stand-in: no real git on PATH")

if args[:1] == ["sandbox"]:
    cmd = args[args.index("--") + 1:]
    with open(os.path.join(here, "sandbox.log"), "a") as log:
        log.write(json.dumps({"cmd": cmd, "cwd": os.getcwd(), "env": dict(os.environ)}) + "\\n")
    if "bundle" in cmd:
        if behavior.get("bundle") == "fail":
            sys.exit(1)
        if behavior.get("bundle") == "big":
            sys.stdout.buffer.write(b"x" * 300000)
            sys.exit(0)
        if behavior.get("bundle") == "slow":
            time.sleep(30)
    elif behavior.get("confines", True):
        target = cmd[-1]
        writing = cmd[0] == "/bin/sh"
        if writing and "/repo/" not in target:
            sys.exit(1)
        if (not writing and os.path.basename(target).startswith("probe-")
                and behavior.get("reads") != "open"):
            sys.exit(1)
    sys.exit(subprocess.run(cmd).returncode)

report = {"argv": args, "env": dict(os.environ), "cwd": os.getcwd(), "stdin": sys.stdin.read()}

def git(*a, cwd=None):
    proc = subprocess.run(["git", *a], capture_output=True, text=True, cwd=cwd)
    return [proc.returncode, (proc.stdout + proc.stderr).strip()]

if behavior.get("shims"):
    git("config", "alias.shove", "push")
    report["shims"] = {" ".join(a): git(*a) for a in (
        ["push"], ["push", "origin", "work"], ["-C", ".", "push"],
        ["-c", "alias.p=push", "p"], ["--config-env", "alias.p=X", "p"], ["send-pack", "x"],
        ["-calias.p=push", "p"], ["-cAlias.p=push", "p"], ["--config-env=alias.p=X", "p"],
        ["-c", "core.pager=cat", "push"], ["--no-pager", "-C", ".", "--git-dir=.git", "push"],
        ["http-push", "x"], ["shove"], ["status", "--short"], ["config", "--get", "user.name"],
        ["config", "--get", "gc.auto"])}
    # From another directory: the alias lives in the repository -C names.
    report["shims"]["elsewhere -C shove"] = git("-C", os.getcwd(), "shove", cwd="/")
    report["shims"]["elsewhere -C status"] = git("-C", os.getcwd(), "status", "--short", cwd="/")
    for name in ("gh", "unitares-github"):
        proc = subprocess.run([name, "pr", "merge"], capture_output=True, text=True)
        report["shims"][name] = [proc.returncode, proc.stderr.strip()]
    subprocess.run([real_git(), "config", "--unset", "alias.shove"])
if behavior.get("merge"):
    report["merge"] = git("merge", "--no-edit", "origin/master")
if behavior.get("commit"):
    open("fixed.txt", "w").write("fixed\\n")
    report["commit"] = [git("add", "fixed.txt"), git("commit", "-m", "fix the blocker"),
                        git("log", "-1", "--format=%an <%ae>")]
if behavior.get("decoys"):
    # A tag and a file with the branch's name.
    git("tag", "work", "refs/remotes/origin/master")
    open("work", "w").write("a file named like the branch\\n")
    git("add", "work")
if behavior.get("move_base"):
    git("update-ref", "refs/remotes/origin/master", "HEAD~1")
if behavior.get("orphans"):
    # What a test run can leave behind: one process in a group of its own
    # that left the repository, and one in a session of its own, with an
    # empty environment, still sitting in it.
    nap = [sys.executable, "-c", "import time; time.sleep(120)"]
    grouped = subprocess.Popen(nap, cwd="/", process_group=0, stdin=subprocess.DEVNULL,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    sessioned = subprocess.Popen(nap, env={}, start_new_session=True, stdin=subprocess.DEVNULL,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    report["orphans"] = [grouped.pid, sessioned.pid]
if behavior.get("stderr"):
    sys.stderr.write(behavior["stderr"] + "\\n")
json.dump(report, open(os.path.join(here, "report.json"), "w"))
time.sleep(behavior.get("sleep", 0))
if behavior.get("final") is not None:
    open(args[args.index("--output-last-message") + 1], "w").write(behavior["final"])
print(json.dumps({"type": "item.completed"}), flush=True)
sys.exit(behavior.get("exit", 0))
"""

GIT_AS = {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
          "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
          "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid"}


def _sh(*args: str, cwd: Path) -> str:
    return subprocess.run(args, cwd=cwd, env={"PATH": os.environ["PATH"], **GIT_AS}, check=True,
                          capture_output=True, text=True).stdout.strip()


class Lane:
    """What the broker prepares: its state directory with a bare mirror, and
    a run directory holding the facts file and a standalone repository on the
    branch ``work`` at the pull request's head, whose one alternate is the
    mirror. Plus the stand-in CLI, a brief and a home directory."""

    def __init__(self, tmp: Path, state: str | None = None) -> None:
        tmp = Path(os.path.realpath(tmp))
        self.tmp = tmp
        # Under a prefix of its own: reading the CLI's installation must not
        # take in the stand-in home directory beside it.
        self.bin = tmp / "stub" / "bin"
        self.bin.mkdir(parents=True)
        (self.bin / "cli").write_text(f"#!{sys.executable}\n{STUB}")
        (self.bin / "cli").chmod(0o700)
        self.behave()
        self.home = tmp / "home"
        self.home.mkdir()
        (self.home / ".gitconfig").write_text(
            "[user]\n\tname = Operator Name\n\temail = operator@example.invalid\n")
        self.brief = tmp / "brief.md"
        self.brief.write_text(BRIEF)
        self.brief.chmod(0o600)
        # What GitHub has: a pull request one commit ahead of where it
        # branched, and a base that has since moved on.
        seed = tmp / "seed"
        seed.mkdir()
        _sh("git", "init", "-q", "-b", "master", cwd=seed)
        (seed / "base.txt").write_text("base\n")
        _sh("git", "add", "base.txt", cwd=seed)
        _sh("git", "commit", "-q", "-m", "base", cwd=seed)
        _sh("git", "checkout", "-q", "-b", "pr", cwd=seed)
        (seed / "pr.txt").write_text("the pull request\n")
        _sh("git", "add", "pr.txt", cwd=seed)
        _sh("git", "commit", "-q", "-m", "the pull request", cwd=seed)
        self.start = _sh("git", "rev-parse", "HEAD", cwd=seed)
        _sh("git", "checkout", "-q", "master", cwd=seed)
        (seed / "moved.txt").write_text("the base moved\n")
        _sh("git", "add", "moved.txt", cwd=seed)
        _sh("git", "commit", "-q", "-m", "the base moved", cwd=seed)
        self.base = _sh("git", "rev-parse", "HEAD", cwd=seed)
        # ``state``: where under the stand-in home the broker keeps its
        # state; by default outside it.
        self.state = self.home / state if state else tmp / "state" / "pr-adopt"
        self.mirror = self.state / "mirrors" / "owner" / "repo.git"
        self.mirror.parent.mkdir(parents=True)
        _sh("git", "clone", "-q", "--bare", str(seed), str(self.mirror), cwd=tmp)
        self.run_dir = self.state / "runs" / "run-1"
        self.run_dir.mkdir(parents=True)
        self.facts = self.run_dir / "facts.json"
        self.facts.write_text(json.dumps({"schema": "cirwel.pr_adopt_facts.v1", "pr": 12}))
        self.result = self.run_dir / "result.json"
        self.bundle = self.run_dir / "out.bundle"
        self.repo = self.run_dir / "repo"
        self.repo.mkdir()
        _sh("git", "init", "-q", "-b", "work", cwd=self.repo)
        self.alternates = self.repo / ".git" / "objects" / "info" / "alternates"
        self.alternates.write_text(f"{self.mirror}/objects\n")
        _sh("git", "update-ref", "refs/heads/work", self.start, cwd=self.repo)
        _sh("git", "update-ref", "refs/remotes/origin/master", self.base, cwd=self.repo)
        _sh("git", "reset", "-q", "--hard", cwd=self.repo)

    def behave(self, **behavior) -> None:
        (self.bin / "behavior.json").write_text(json.dumps(behavior))

    def environ(self, backend: str = "codex", **extra: str) -> dict[str, str]:
        environ = {
            "ADOPT_BACKEND": backend, "ADOPT_CLI": str(self.bin / "cli"),
            "ADOPT_STATE_DIR": str(self.state), "ADOPT_BRIEF": str(self.brief),
            "ADOPT_RUN_DIR": str(self.run_dir), "ADOPT_BASE_REF": "origin/master",
            "ADOPT_BLOCKER": "behind",
            "PATH": os.environ["PATH"], "HOME": str(self.home), "LANG": "C",
            "AGENT_ORCHESTRATOR_BEARER_TOKEN": "bearer", "GH_TOKEN": "gh", "GITHUB_TOKEN": "ghs",
            "UNITARES_GITHUB_APP_PRIVATE_KEY_PATH": "/key.pem", "OPENAI_API_KEY": "metered",
            "SSH_AUTH_SOCK": "/agent.sock", "UNITARES_CLIENT_SESSION_ID": "session",
        }
        environ.update(extra)
        return environ

    def run(self, backend: str = "codex", **extra: str) -> tuple[int, dict | None, str]:
        err = io.StringIO()
        code = client.run(self.environ(backend, **extra), io.StringIO(), err)
        result = json.loads(self.result.read_text()) if self.result.exists() else None
        return code, result, err.getvalue()

    def report(self) -> dict:
        return json.loads((self.bin / "report.json").read_text())

    def sandboxed(self) -> list[dict]:
        log = self.bin / "sandbox.log"
        return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []

    def again(self) -> None:
        """A run directory is used once. For a test that runs twice, put it
        back as the broker made it."""
        subprocess.run(["rm", "-rf", str(self.run_dir / "work"), str(self.run_dir / "bin"),
                        str(self.bundle), str(self.result)], check=True)

    def started(self) -> bool:
        return (self.bin / "report.json").exists()

    def head(self) -> str:
        return _sh("git", "rev-parse", "refs/heads/work", cwd=self.repo)

    def table(self) -> str:
        return next(arg for arg in self.report()["argv"] if ".filesystem=" in arg)


def _stand_ins(made: Lane, monkeypatch) -> None:
    # The machine's own administrator codex configuration, if any, is not
    # what these tests are about.
    monkeypatch.setattr(client._sibling("codex_app_server_client"), "admin_config_conflict",
                        lambda paths=None: None)
    # The stand-in home is this user's home as far as the client can tell.
    monkeypatch.setattr(client, "passwd_home", lambda: str(made.home))
    # A stand-in for the shared temporary directories too: on Linux the test
    # directories themselves are under /tmp.
    monkeypatch.setattr(client, "shared_temp_roots", lambda: [str(made.tmp / "shared-tmp")])
    # And for where programs may be installed: the stand-in CLI is not under
    # /usr or the like.
    monkeypatch.setattr(client, "SYSTEM_READ_ROOTS", (*REAL_ROOTS, str(made.tmp / "stub")))


@pytest.fixture
def lane(tmp_path: Path, monkeypatch) -> Lane:
    made = Lane(tmp_path)
    _stand_ins(made, monkeypatch)
    return made


_ADMIN_CONFIG = client._sibling("codex_app_server_client").admin_config_conflict()


@pytest.fixture
def process_lane(tmp_path: Path):
    """A lane for the tests that start the client as a process of its own,
    where no stand-in reaches: the real home directory, and a directory that
    is not under a shared temporary one (the test directory is, on Linux)."""
    if _ADMIN_CONFIG is not None:
        pytest.skip(f"this machine has administrator codex configuration ({_ADMIN_CONFIG}), "
                    "which the lane refuses to run under")
    base = Path(os.path.realpath(tmp_path))
    shared = [os.path.realpath(root) for root in client.shared_temp_roots()]
    borrowed = None
    if any(str(base).startswith(root + os.sep) for root in shared):
        borrowed = CLIENT.parents[3] / ".pytest_cache" / f"adopt-lane-{os.getpid()}-{time.time_ns()}"
        borrowed.mkdir(parents=True)
        base = borrowed
    made = Lane(base)
    made.home = Path(os.path.realpath(os.path.expanduser("~")))
    try:
        yield made
    finally:
        if borrowed:
            subprocess.run(["chmod", "-R", "u+rwx", str(borrowed)], capture_output=True)
            subprocess.run(["rm", "-rf", str(borrowed)], capture_output=True)


FIXED = "ADOPT_RESULT: fixed attempts=1: merged the base and fixed the import"
REAL_ROOTS = client.SYSTEM_READ_ROOTS

# The tests that start the client as a process of its own cannot stand in for
# anything inside it, so they start it through this: the client, with the
# stand-in CLI's directory added to where programs may be installed.
LAUNCHER = """
import importlib.util, os, sys
spec = importlib.util.spec_from_file_location("adopt_lane_client", {client!r})
module = importlib.util.module_from_spec(spec)
sys.modules["adopt_lane_client"] = module
spec.loader.exec_module(module)
module.SYSTEM_READ_ROOTS = (*module.SYSTEM_READ_ROOTS, {stub!r})
sys.exit(module.run(dict(os.environ)))
"""


def _launch(lane) -> list[str]:
    launcher = lane.bin / "launcher.py"
    launcher.write_text(LAUNCHER.format(client=str(CLIENT), stub=str(lane.tmp / "stub")))
    return [sys.executable, "-I", str(launcher)]


# ---------- the request's variables ----------

def test_patterns_and_limits_match_the_profile_generator():
    from tests.test_orchestrator_profiles import gen

    assert gen.ADOPT_RUN_NAME_PATTERN == client.RUN_NAME_PATTERN
    assert gen.ADOPT_BASE_REF_PATTERN == client.BASE_REF_PATTERN
    assert gen.ADOPT_BLOCKERS == client.BLOCKERS
    assert set(gen.ADOPT_BACKENDS) == set(client.FAMILIES)
    assert client.DEADLINE_S * 1000 < gen.ADOPT_MAX_RUNTIME_MS
    slack_ms = gen.ADOPT_MAX_RUNTIME_MS - client.DEADLINE_S * 1000
    assert slack_ms >= (client.KILL_GRACE_S * 2 + client.BUNDLE_TIMEOUT_S) * 1000


def test_quota_markers_are_the_host_availability_ones():
    from src.mcp_handlers.support import host_availability

    assert client.QUOTA_MARKERS == host_availability._QUOTA_MARKERS


def test_the_default_model_is_the_one_the_review_gate_runs():
    gate = (CLIENT.parents[3] / "scripts" / "dev" / "review_gate.py").read_text()
    assert f'codex_model: str = "{client.CODEX_DEFAULT_MODEL}"' in gate


def test_the_prepared_request_is_accepted(lane):
    environ = lane.environ()
    assert client.run_dir(environ) == (str(lane.run_dir), str(lane.state))
    assert client.base_ref(environ) == "origin/master"
    assert client.blocker(environ) == "behind"


@pytest.mark.parametrize("value", [
    "{state}/runs/run-1/", "{state}/runs/run-1/repo", "{state}/runs/../runs/run-1",
    "{state}/runs/", "{state}/runs", "{state}/runs/.", "{state}/runs/..", "{state}/runs/run 1",
    "{state}/runs/run-1\n", "{state}/runs/absent", "{state}/mirrors/owner/repo.git",
    "/elsewhere/runs/run-1", "runs/run-1", "",
])
def test_run_directories_refused(lane, value):
    with pytest.raises(client.Refusal):
        client.run_dir(lane.environ(ADOPT_RUN_DIR=value.format(state=lane.state)))


def test_a_run_directory_that_is_a_link_out_of_the_state_directory_is_refused(lane):
    outside = lane.tmp / "outside"
    outside.mkdir()
    (lane.state / "runs" / "linked").symlink_to(outside)
    with pytest.raises(client.Refusal, match="not a directory of that name"):
        client.run_dir(lane.environ(ADOPT_RUN_DIR=str(lane.state / "runs" / "linked")))


@pytest.mark.parametrize("value", ["origin/master", "origin/main", "origin/release/4.1",
                                   "origin/claude/adopt-lane_x"])
def test_base_refs_accepted(lane, value):
    assert client.base_ref(lane.environ(ADOPT_BASE_REF=value)) == value


@pytest.mark.parametrize("value", [
    "", "master", "origin/", "upstream/master", "origin/master;rm", "origin/a b", "origin/a..b",
    "origin/../heads/x", "origin/x\n", "--upload-pack=x", "origin/a//b", "origin/x.lock",
    "refs/remotes/origin/master", "origin/x~1", "origin/x^", "origin/x:y",
])
def test_base_refs_refused(lane, value):
    with pytest.raises(client.Refusal):
        client.base_ref(lane.environ(ADOPT_BASE_REF=value))


@pytest.mark.parametrize("value", ["conflict", "behind", "failing_check"])
def test_blockers_accepted(lane, value):
    assert client.blocker(lane.environ(ADOPT_BLOCKER=value)) == value


@pytest.mark.parametrize("value", ["", "Behind", "stale", "behind ", "behind\n", "failing check",
                                   "please also update the changelog"])
def test_blockers_refused(lane, value):
    with pytest.raises(client.Refusal):
        client.blocker(lane.environ(ADOPT_BLOCKER=value))


def test_an_unusable_run_directory_leaves_nothing_and_never_starts(lane):
    code, result, err = lane.run(ADOPT_RUN_DIR=str(lane.tmp / "elsewhere"))
    assert code == client.EXIT_BAD_INPUT and result is None
    assert "ADOPT_RUN_DIR" in err and not lane.started()


@pytest.mark.parametrize("change, said", [
    ({"ADOPT_BLOCKER": "tidy"}, "ADOPT_BLOCKER"),
    ({"ADOPT_BASE_REF": "master"}, "ADOPT_BASE_REF"),
    ({"ADOPT_BASE_REF": "origin/absent"}, "does not resolve"),
    ({"ADOPT_BACKEND": "claude"}, "ADOPT_BACKEND"),
    ({"ADOPT_BACKEND": "agy"}, "no agy adoption lane"),
    ({"ADOPT_BRIEF": "/nonexistent/brief.md"}, "brief"),
    ({"ADOPT_CLI": "relative"}, "ADOPT_CLI"),
    ({"ADOPT_CLI": "/nonexistent/codex"}, "not an executable file"),
    ({"PATH": "/nonexistent/bin"}, "no git in a system directory on PATH"),
    ({"ADOPT_DEADLINE_S": "soon"}, "ADOPT_DEADLINE_S"),
    ({"ADOPT_DEADLINE_S": "inf"}, "ADOPT_DEADLINE_S"),
    ({"ADOPT_DEADLINE_S": "nan"}, "ADOPT_DEADLINE_S"),
    ({"ADOPT_DEADLINE_S": "0"}, "ADOPT_DEADLINE_S"),
    ({"HOME": ""}, "HOME"),
    ({"HOME": "relative/home"}, "HOME"),
    ({"HOME": "/nonexistent/home"}, "HOME"),
    ({"CODEX_HOME": "relative/codex"}, "CODEX_HOME"),
])
def test_a_refused_request_writes_an_error_result_and_never_starts(lane, change, said):
    code, result, err = lane.run(**change)
    assert code == client.EXIT_BAD_INPUT
    assert result["status"] == "error" and said in result["reason"] and said in err
    assert result["schema"] == "cirwel.pr_adopt_result.v2" and result["attempts"] == 0
    assert not lane.started() and not lane.bundle.exists()


def test_there_is_no_agy_lane(lane):
    assert list(client.FAMILIES) == ["codex"]
    _, result, _ = lane.run("agy")
    assert "keychain" in result["reason"] and result["family"] == ""
    for gone in ("seatbelt_profile", "agy_command", "read_pointers", "run_objects_dir",
                 "branch_head", "writable_paths", "remove_tree"):
        assert not hasattr(client, gone)


# ---------- the repository the broker built ----------

def _refused(lane, why: str) -> None:
    code, result, _ = lane.run()
    assert code == client.EXIT_BAD_INPUT and result["status"] == "error", result
    assert why in result["reason"], result["reason"]
    assert not lane.started() and not lane.bundle.exists()


def test_a_missing_repository_is_refused(lane):
    subprocess.run(["rm", "-rf", str(lane.repo)], check=True)
    _refused(lane, "not a standalone git repository")
    lane.repo.mkdir()
    _refused(lane, "not a standalone git repository")


def test_a_linked_worktree_is_refused(lane):
    # The shape of the design this one replaced: the model's directory was a
    # worktree of someone else's repository.
    subprocess.run(["rm", "-rf", str(lane.repo)], check=True)
    owner = lane.tmp / "owner"
    _sh("git", "clone", "-q", str(lane.mirror), str(owner), cwd=lane.tmp)
    _sh("git", "worktree", "add", "-q", str(lane.repo), "-b", "work", cwd=owner)
    _refused(lane, "not a standalone git repository")


def test_a_repository_on_another_branch_is_refused(lane):
    _sh("git", "checkout", "-q", "-b", "other", cwd=lane.repo)
    _refused(lane, "not on the branch work")
    _sh("git", "checkout", "-q", "--detach", "work", cwd=lane.repo)
    _refused(lane, "not on the branch work")


@pytest.mark.parametrize("untracked", [True, False])
def test_a_dirty_tree_is_refused(lane, untracked):
    (lane.repo / "left.txt").write_text("a\n")
    if not untracked:
        _sh("git", "add", "left.txt", cwd=lane.repo)
    _refused(lane, "uncommitted or untracked")


def test_a_repository_with_a_remote_is_refused(lane):
    _sh("git", "remote", "add", "origin", "https://example.invalid/x.git", cwd=lane.repo)
    _refused(lane, "has a remote")


@pytest.mark.parametrize("how", ["none", "two", "outside", "the mirrors directory", "a file",
                                 "relative", "a link", "missing"])
def test_anything_but_one_alternate_under_the_mirrors_is_refused(lane, how, monkeypatch):
    outside = lane.tmp / "outside" / "objects"
    outside.mkdir(parents=True)
    link = lane.state / "mirrors" / "link"
    link.symlink_to(lane.mirror / "objects")  # a link to the right place is still a link
    # From repo/.git/objects, as git itself would resolve it: the mirror's
    # objects, by a relative path.
    relative = os.path.relpath(lane.mirror / "objects", lane.repo / ".git" / "objects")
    assert (lane.repo / ".git" / "objects" / relative).resolve() == lane.mirror / "objects"
    lane.alternates.write_text({
        "none": "", "two": f"{lane.mirror}/objects\n{outside}\n", "outside": f"{outside}\n",
        "the mirrors directory": f"{lane.state}/mirrors\n", "a file": f"{lane.mirror}/HEAD\n",
        "relative": f"{relative}\n", "a link": f"{link}\n",
        "missing": f"{lane.state}/mirrors/owner/absent.git/objects\n",
    }[how])
    # The alternates file is checked before any git runs in the repository.
    monkeypatch.setattr(client, "_git", lambda *args, **kwargs: pytest.fail("git ran first"))
    code, result, _ = lane.run()
    assert code == client.EXIT_BAD_INPUT and not lane.started()
    assert "exactly one alternate" in result["reason"]


def test_a_run_directory_without_facts_or_with_a_bundle_already_is_refused(lane):
    lane.bundle.write_text("left over")
    code, result, _ = lane.run()
    assert code == client.EXIT_BAD_INPUT and "already holds out.bundle" in result["reason"]
    assert lane.bundle.read_text() == "left over" and not lane.started()
    lane.bundle.unlink()
    lane.facts.unlink()
    _refused(lane, "no facts.json")


@pytest.mark.parametrize("name", ["work", "bin"])
def test_work_and_bin_are_the_clients_to_create(lane, name):
    # The broker makes the run directory, repo/ and facts.json and nothing
    # else; either of these already there, even empty, is a refusal.
    (lane.run_dir / name).mkdir()
    _refused(lane, f"already holds {name}")
    assert not list((lane.run_dir / name).iterdir())


def test_a_fix_without_a_merge_bundles_with_one_prerequisite(lane, tmp_path):
    lane.behave(commit=True, final=FIXED)
    code, result, _ = lane.run()
    assert (code, result["status"]) == (0, "fixed")
    header = lane.bundle.read_bytes().split(b"\n\n", 1)[0].decode().splitlines()
    assert [line.split()[0] for line in header[1:] if line.startswith("-")] == [f"-{lane.start}"]
    assert _fetch(lane, Path(os.path.realpath(tmp_path))) == lane.head()


def test_a_tag_and_a_file_named_like_the_branch_change_nothing(lane, tmp_path):
    lane.behave(merge=True, decoys=True, commit=True, final=FIXED)
    code, result, err = lane.run()
    assert (code, result["status"]) == (0, "fixed"), (result, err)
    assert _sh("git", "rev-parse", "refs/tags/work", cwd=lane.repo) == lane.base
    assert (lane.repo / "work").is_file()
    header = lane.bundle.read_bytes().split(b"\n\n", 1)[0].decode().splitlines()
    assert [line for line in header[1:] if not line.startswith("-")] == [
        f"{lane.head()} refs/heads/work"]
    assert _fetch(lane, Path(os.path.realpath(tmp_path))) == lane.head() != lane.base


def test_the_exclusions_are_the_commits_read_before_the_run_not_names(lane):
    # A run that moves the base ref does not change what is left out.
    lane.behave(merge=True, commit=True, move_base=True, final=FIXED)
    lane.run()
    made = next(entry for entry in lane.sandboxed() if "bundle" in entry["cmd"])
    assert made["cmd"][-3:] == [f"^{lane.start}", f"^{lane.base}", "--"]
    assert _sh("git", "rev-parse", "refs/remotes/origin/master", cwd=lane.repo) != lane.base


# ---------- the command line and what the run can reach ----------

def test_codex_runs_in_the_repository_under_the_runs_profile(lane):
    lane.behave(final="ADOPT_RESULT: no_change_needed attempts=0: already merged")
    code, result, _ = lane.run()
    assert code == 0
    report = lane.report()
    argv = report["argv"]
    assert argv[:6] == ["exec", "--ignore-user-config", "--ephemeral", "--json", "--color",
                        "never"]
    assert argv[-1] == "-" and argv[-3] == "--output-last-message"
    assert argv[argv.index("-C") + 1] == str(lane.repo) == report["cwd"]
    assert argv[argv.index("--model") + 1] == client.CODEX_DEFAULT_MODEL == result["model"]
    assert "--dangerously-bypass-approvals-and-sandbox" not in argv
    assert "--sandbox" not in argv  # the legacy modes ignore the permission profile
    overrides = [argv[i + 1] for i, arg in enumerate(argv) if arg == "-c"]
    assert 'approval_policy="never"' in overrides and "project_doc_max_bytes=0" in overrides
    assert "features.hooks=false" in overrides and "features.plugins=false" in overrides
    table = lane.table()
    # Writes: the run's repository and its private scratch. Nothing else.
    assert re.findall(r'"([^"]+)"="write"', table) == [
        str(lane.repo), str(lane.repo / ".git"), str(lane.run_dir / "work")]
    # Reads are granted by name from nothing: the fixed system directories
    # that exist here, and three paths of the run's own. Nothing else, and
    # nothing for any program by itself.
    assert '":root"="deny"' in table and '":minimal"="read"' in table
    readable = re.findall(r'"([^"]+)"="read"', table)
    assert readable == [":minimal", *(root for root in client.SYSTEM_READ_ROOTS
                                      if os.path.isdir(root)),
                        str(lane.mirror / "objects"), str(lane.facts), str(lane.run_dir / "bin")]
    assert str(lane.brief) not in table  # the brief is in the prompt
    assert str(lane.result) not in table and str(lane.bundle) not in table
    for denied in client.denied_reads(str(lane.home)):
        assert f'"{denied}"="deny"' in table
    assert f'"{lane.tmp}/shared-tmp"="deny"' in table
    include = json.loads(next(o for o in overrides if o.startswith(
        "shell_environment_policy.include_only=")).split("=", 1)[1])
    assert {"PATH", "GIT_CONFIG_GLOBAL", "GIT_AUTHOR_NAME", "GIT_CONFIG_COUNT"} <= set(include)
    assert not any(client.env_denied(name) for name in include)
    assert "GIT_OBJECT_DIRECTORY" not in include
    assert f'shell_environment_policy.set.GIT_CONFIG_GLOBAL="{os.devnull}"' in overrides
    assert (result["family"], result["status"]) == ("openai", "no_change_needed")


def test_codex_runs_the_operators_configured_model(lane):
    (lane.home / ".codex").mkdir()
    (lane.home / ".codex" / "config.toml").write_text(
        'model = "gpt-9-test"\nmodel_reasoning_effort = "high"\n[mcp_servers.x]\ncommand = "y"\n')
    lane.behave(final="ADOPT_RESULT: stopped attempts=0: nothing")
    _, result, _ = lane.run()
    argv = lane.report()["argv"]
    assert argv[argv.index("--model") + 1] == "gpt-9-test" == result["model"]
    assert 'model_reasoning_effort="high"' in argv
    (lane.home / ".codex" / "config.toml").write_text(
        'model = "gpt-9-test"\nmodel_reasoning_effort = "hi.gh"\n')
    assert client.codex_model(str(lane.home / ".codex")) == ("gpt-9-test", None)


def test_the_model_gets_only_the_brief_and_the_validated_values(lane):
    lane.behave(final="ADOPT_RESULT: stopped attempts=0: nothing")
    lane.run(ADOPT_BLOCKER="failing_check")
    assert lane.report()["stdin"] == (
        BRIEF + "\n## This run\n\n"
        f"- Repository: {lane.repo}\n- Branch: work\n- ADOPT_BASE_REF: origin/master\n"
        f"- ADOPT_BLOCKER: failing_check\n- Facts file: {lane.facts}\n")


def test_a_codex_that_does_not_confine_is_refused_before_the_model_runs(lane):
    lane.behave(confines=False, final=FIXED, commit=True)
    code, result, _ = lane.run()
    assert code == client.EXIT_BAD_INPUT and result["status"] == "error"
    assert "does not enforce" in result["reason"]
    assert not lane.started() and lane.head() == lane.start


def test_the_probe_checks_writes_and_reads_both_ways_and_leaves_nothing(lane):
    lane.behave(final="ADOPT_RESULT: stopped attempts=0: nothing")
    code, result, _ = lane.run()
    assert (code, result["status"]) == (0, "stopped")
    write_in, write_out, read_canary, read_facts = [entry["cmd"] for entry in lane.sandboxed()]
    # A write that must succeed, inside the repository.
    assert write_in[0] == "/bin/sh" and write_in[-1].startswith(str(lane.repo / ".git") + "/")
    # A write that must fail: outside the write set, and under neither the
    # working directory nor TMPDIR.
    env = lane.report()["env"]
    assert write_out[0] == "/bin/sh" and os.path.dirname(write_out[-1]) == str(lane.run_dir)
    assert not write_out[-1].startswith((str(lane.repo), env["TMPDIR"]))
    # A read that must fail: a canary of the client's own, in the state
    # directory, outside the run directory.
    assert read_canary[0] == "/bin/cat" and os.path.dirname(read_canary[-1]) == str(lane.state)
    assert os.path.basename(read_canary[-1]).startswith("probe-")
    # A read that must succeed.
    assert read_facts == ["/bin/cat", str(lane.facts)]
    # Nothing of the probe is left anywhere.
    for path in (write_in[-1], write_out[-1], read_canary[-1]):
        assert not os.path.exists(path), path
    assert not list(lane.state.glob("probe-*")) and not list(lane.run_dir.glob("probe-*"))
    assert _sh("git", "status", "--porcelain", cwd=lane.repo) == ""


def test_a_sandbox_that_restricts_writes_but_not_reads_is_refused(lane):
    lane.behave(reads="open", final=FIXED, commit=True)
    code, result, _ = lane.run()
    assert code == client.EXIT_BAD_INPUT and result["status"] == "error"
    assert "does not enforce" in result["reason"] and "read" in result["reason"]
    assert not lane.started() and lane.head() == lane.start
    assert not list(lane.state.glob("probe-*")) and not list(lane.run_dir.glob("probe-*"))


def test_a_sandbox_that_cannot_write_the_repository_or_read_the_facts_is_refused(lane, monkeypatch):
    real_run = subprocess.run

    def no_repo_writes(args, *rest, **kwargs):
        if "sandbox" in args[:2] and args[-1].startswith(str(lane.repo)):
            return subprocess.CompletedProcess(args, 1, b"", b"")
        return real_run(args, *rest, **kwargs)

    monkeypatch.setattr(client.subprocess, "run", no_repo_writes)
    code, result, _ = lane.run()
    assert code == client.EXIT_BAD_INPUT and "write" in result["reason"]
    monkeypatch.undo()
    _stand_ins(lane, monkeypatch)
    lane.again()

    def no_facts(args, *rest, **kwargs):
        if "sandbox" in args[:2] and args[-1] == str(lane.facts):
            return subprocess.CompletedProcess(args, 1, b"", b"")
        return real_run(args, *rest, **kwargs)

    monkeypatch.setattr(client.subprocess, "run", no_facts)
    code, result, _ = lane.run()
    assert code == client.EXIT_BAD_INPUT and "facts" in result["reason"]
    assert not lane.started()


def test_administrator_codex_configuration_refuses_the_lane(lane, monkeypatch):
    monkeypatch.setattr(client._sibling("codex_app_server_client"), "admin_config_conflict",
                        lambda paths=None: "/etc/codex/managed_config.toml")
    code, result, _ = lane.run()
    assert code == client.EXIT_BAD_INPUT
    assert result["status"] == "error" and "administrator codex configuration" in result["reason"]


def test_the_confinement_probe_runs_with_the_childs_scrubbed_environment(lane, monkeypatch):
    monkeypatch.setenv("GH_TOKEN", "from-the-process")
    monkeypatch.setenv("AGENT_ORCHESTRATOR_BEARER_TOKEN", "from-the-process")
    lane.behave(final="ADOPT_RESULT: stopped attempts=0: nothing")
    lane.run()
    probes = lane.sandboxed()
    assert len(probes) == 4 and all(probe["cwd"] == str(lane.repo) for probe in probes)
    for probe in probes:
        assert probe["env"] == lane.report()["env"]
        assert "from-the-process" not in probe["env"].values()


# ---------- where the run's directories may be ----------

def test_the_deployed_layout_under_local_state_is_accepted(tmp_path, monkeypatch):
    made = Lane(tmp_path, state=".local/state/cirwel/pr-adopt")
    _stand_ins(made, monkeypatch)
    made.behave(merge=True, commit=True, final=FIXED)
    code, result, err = made.run()
    assert (code, result["status"]) == (0, "fixed"), err
    table = made.table()
    assert f'"{made.home}/.local/state/unitares"="deny"' in table
    # Under the home directory the run can reach its own directory's files
    # and the mirror's objects, and nothing else.
    granted = re.findall(r'"([^"]+)"="(?:read|write)"', table)
    under_home = [path for path in granted if path.startswith(str(made.home) + "/")]
    assert sorted(under_home) == sorted(str(path) for path in (
        made.repo, made.repo / ".git", made.run_dir / "work", made.run_dir / "bin", made.facts,
        made.mirror / "objects"))


@pytest.mark.parametrize("state, which", [
    (".local/state/unitares/pr-adopt", ".local/state/unitares"),
    (".config/cirwel/pr-adopt", ".config"),
])
def test_a_state_directory_under_a_denied_one_is_refused(tmp_path, monkeypatch, state, which):
    made = Lane(tmp_path, state=state)
    _stand_ins(made, monkeypatch)
    code, result, _ = made.run()
    assert code == client.EXIT_BAD_INPUT and result["status"] == "error"
    assert "needed path under a denied directory" in result["reason"] and which in result["reason"]
    assert not made.started()
    assert sorted(path.name for path in made.run_dir.iterdir()) == ["facts.json", "repo",
                                                                    "result.json"]


def test_a_run_under_a_shared_temporary_directory_is_refused(lane, monkeypatch):
    monkeypatch.setattr(client, "shared_temp_roots", lambda: [str(lane.tmp)])
    _refused(lane, "needed path under a denied directory")


def test_home_must_be_this_users(lane):
    link = lane.tmp / "home-link"
    link.symlink_to(lane.home)  # the same directory by another name is the same home
    assert client.home_dir({"HOME": str(link)}) == str(lane.home)
    environ = lane.environ()
    del environ["HOME"]
    err = io.StringIO()
    assert client.run(environ, io.StringIO(), err) == client.EXIT_BAD_INPUT
    assert "HOME" in err.getvalue()


def test_codex_home_is_under_the_home_directory_and_always_denied(lane):
    home = str(lane.home)
    assert client.codex_home({}, home) == str(lane.home / ".codex")
    custom = lane.home / "logins" / "codex"
    custom.mkdir(parents=True)
    (custom / "auth.json").write_text("{}")
    link = lane.home / "codex-link"
    link.symlink_to(custom)
    assert client.codex_home({"CODEX_HOME": str(link)}, home) == str(link)
    # Anywhere else it could sit inside a directory the run may read.
    for outside in (str(lane.tmp / "ch"), "/opt/homebrew/var/codex", "/usr/local/codex"):
        with pytest.raises(client.Refusal, match="CODEX_HOME"):
            client.codex_home({"CODEX_HOME": outside}, home)
        code, result, _ = lane.run(CODEX_HOME=outside)
        assert code == client.EXIT_BAD_INPUT and "CODEX_HOME" in result["reason"]
        assert not lane.started()
        lane.again()
    lane.behave(final="ADOPT_RESULT: stopped attempts=0: nothing")
    lane.run(CODEX_HOME=str(link))
    assert lane.report()["env"]["CODEX_HOME"] == str(link)
    table = lane.table()
    assert f'"{link}"="deny"' in table and f'"{custom}"="deny"' in table
    lane.again()
    lane.run()
    assert lane.report()["env"]["CODEX_HOME"] == str(lane.home / ".codex")
    assert f'"{lane.home}/.codex"="deny"' in lane.table()


@pytest.mark.parametrize("which", ["the run directory", "the mirror"])
def test_a_codex_home_that_holds_what_the_run_needs_is_refused(tmp_path, monkeypatch, which):
    # The deployed layout, with the state directory under the home directory.
    made = Lane(tmp_path, state=".local/state/cirwel/pr-adopt")
    _stand_ins(made, monkeypatch)
    holder = made.state / "runs" if which == "the run directory" else made.state / "mirrors"
    code, result, _ = made.run(CODEX_HOME=str(holder))
    assert code == client.EXIT_BAD_INPUT and not made.started()
    assert result["reason"] == (
        f"refused: needed path under a denied directory: {which} is under {holder}")


def test_credential_denials_cover_every_spelling_with_no_exceptions(tmp_path, monkeypatch):
    tmp = Path(os.path.realpath(tmp_path))
    real_home, dotfiles = tmp / "real-home", tmp / "dotfiles"
    (dotfiles / "config" / "gh").mkdir(parents=True)
    (dotfiles / "keys").mkdir()
    real_home.mkdir()
    (real_home / ".config").symlink_to(dotfiles / "config")  # a symlinked entry
    (real_home / ".gnupg").symlink_to(dotfiles / "keys")
    home = tmp / "home-link"
    home.symlink_to(real_home)                               # a symlinked home
    monkeypatch.setattr(client, "shared_temp_roots", lambda: ["/shared-a", "/shared-b"])
    denied = client.denied_reads(str(home))
    for path in (home / ".config", real_home / ".config", dotfiles / "config",
                 home / ".gnupg", real_home / ".gnupg", dotfiles / "keys",
                 real_home / ".aws", real_home / ".codex", real_home / "Library" / "Keychains",
                 "/shared-a", "/shared-b", *client.DENIED_SYSTEM_READS):
        assert str(path) in denied, path
    assert len(denied) == len(set(denied))
    # Reaching a needed path through any spelling of a denied one is caught.
    for needed in (home / ".config" / "tool" / "runs", real_home / ".config" / "x",
                   dotfiles / "config" / "x", dotfiles / "keys", "/shared-a/run/work"):
        with pytest.raises(client.Refusal, match="needed path under a denied directory"):
            client.require_reachable({"the state directory": str(needed)}, denied)
    client.require_reachable({"a": str(real_home / ".local" / "state" / "cirwel" / "pr-adopt"),
                              "b": str(tmp / "elsewhere"), "c": "/etc"}, denied)


def _program(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\n")
    path.chmod(0o700)
    return path


def test_required_programs_must_be_installed_under_a_system_directory(lane, monkeypatch):
    system = lane.tmp / "system"
    monkeypatch.setattr(client, "SYSTEM_READ_ROOTS", (str(system),))
    inside = _program(system / "bin" / "tool")
    client.require_system("the tool", str(inside))
    # Under the home directory, in a version manager's tree or anywhere else:
    # refused, never granted.
    at_home = _program(lane.home / "tools" / "py" / "bin" / "tool")
    (system / "bin" / "linked").symlink_to(at_home)  # a system name for a home install
    for refused in (at_home, system / "bin" / "linked", lane.tmp / "elsewhere" / "tool"):
        with pytest.raises(client.Refusal, match="the tool is not installed under a system"):
            client.require_system("the tool", str(refused))


def test_the_commands_path_is_the_system_directories_on_path_and_nothing_else(lane, monkeypatch):
    system = lane.tmp / "system"
    monkeypatch.setattr(client, "SYSTEM_READ_ROOTS", (str(system),))
    for made in (system / "bin", system / "sbin", lane.home / ".local" / "bin",
                 lane.home / "tools" / "bin", lane.tmp / "elsewhere"):
        made.mkdir(parents=True)
    (system / "links").symlink_to(lane.home / "tools" / "bin")  # resolves under home
    entries = [lane.home / ".local" / "bin", system / "bin", lane.home / "tools" / "bin",
               system / "links", lane.tmp / "elsewhere", system / "missing", system / "sbin",
               system / "bin", Path("relative")]
    assert client.system_path(os.pathsep.join(str(entry) for entry in entries)) == [
        str(system / "bin"), str(system / "sbin")]
    _program(system / "sbin" / "python3")
    assert client.find_program("python3", [str(system / "bin"), str(system / "sbin")],
                               "a system python") == str(system / "sbin" / "python3")
    with pytest.raises(client.Refusal, match="no git in a system directory on PATH"):
        client.find_program("git", [str(system / "bin")], "git")


def test_a_cli_outside_the_system_directories_is_refused(lane):
    elsewhere = _program(lane.tmp / "elsewhere" / "bin" / "codex")
    code, result, _ = lane.run(ADOPT_CLI=str(elsewhere))
    assert code == client.EXIT_BAD_INPUT
    assert "codex is not installed under a system directory" in result["reason"]
    at_home = _program(lane.home / ".local" / "bin" / "codex")
    lane.again()
    code, result, _ = lane.run(ADOPT_CLI=str(at_home))
    assert code == client.EXIT_BAD_INPUT and "not installed under a system" in result["reason"]
    assert not lane.started()


def test_the_run_gets_a_path_of_system_directories_and_a_system_python_for_the_shim(lane):
    extra = lane.home / "tools" / "bin"
    extra.mkdir(parents=True)
    lane.behave(final="ADOPT_RESULT: stopped attempts=0: nothing")
    lane.run(PATH=os.pathsep.join([str(extra), str(lane.tmp / "elsewhere"), os.environ["PATH"]]))
    path = lane.report()["env"]["PATH"].split(os.pathsep)
    assert path[0] == str(lane.run_dir / "bin")
    assert path[1:] and all(client.under_system_root(entry) for entry in path[1:])
    assert not [entry for entry in path if entry.startswith(str(lane.home))]
    # The shim runs under a python from one of those directories, whatever
    # interpreter (a virtualenv's, say) is running the client.
    shebang = (lane.run_dir / "bin" / "git").read_text().splitlines()[0]
    interpreter = shebang[2:].split()[0]
    assert os.path.dirname(interpreter) in path[1:] and client.under_system_root(interpreter)


# ---------- the environment ----------

QUIET_GIT = {"gc.auto": "0", "maintenance.auto": "false", "gc.autoDetach": "false",
             "core.commitGraph": "false", "gc.writeCommitGraph": "false",
             "fetch.writeCommitGraph": "false", "pack.writeReverseIndex": "false",
             "core.multiPackIndex": "false", "core.excludesFile": os.devnull,
             "core.attributesFile": os.devnull}


def _config_from(env: dict) -> dict:
    return {env[f"GIT_CONFIG_KEY_{i}"]: env[f"GIT_CONFIG_VALUE_{i}"]
            for i in range(int(env["GIT_CONFIG_COUNT"]))}


def test_scrub_removes_credentials_and_github_paths():
    env = {
        "PATH": "/bin", "HOME": "/h", "LANG": "C", "TMPDIR": "/t",
        "AGENT_ORCHESTRATOR_BEARER_TOKEN": "x", "GH_TOKEN": "x", "GH_HOST": "x", "GH_CONFIG_DIR": "x",
        "GITHUB_TOKEN": "x", "GITHUB_APP_ID": "x", "GITHUB_APP_PRIVATE_KEY": "x",
        "UNITARES_GITHUB_APP_INSTALLATION_ID": "x", "UNITARES_HTTP_API_TOKEN": "x",
        "ANTHROPIC_API_KEY": "x", "OPENAI_API_KEY": "x", "GEMINI_API_KEY": "x",
        "GOOGLE_APPLICATION_CREDENTIALS": "x", "SSH_AUTH_SOCK": "x", "GIT_ASKPASS": "x",
        "GIT_SSH_COMMAND": "x", "LEASE_PLANE_BEARER_TOKEN": "x", "SOME_SERVICE_SECRET": "x",
        "db_password": "x", "gh_token": "x", "XDG_RUNTIME_DIR": "/run/user/501",
        # Anything named like a key, whatever kind.
        "SIGNING_KEY": "x", "SSH_KEY_PATH": "x", "DEPLOY_KEYFILE": "x", "license_key": "x",
        "GIT_CONFIG_KEY_PATH": "x",
    }
    assert client.scrub(env) == {"PATH": "/bin", "HOME": "/h", "LANG": "C", "TMPDIR": "/t"}
    # The one exception is by exact shape: the numbered names the client's
    # own fixed git configuration travels in.
    assert not client.env_denied("GIT_CONFIG_KEY_0") and not client.env_denied("GIT_CONFIG_KEY_17")
    for name in ("GIT_CONFIG_KEY_", "GIT_CONFIG_KEY_X", "GIT_CONFIG_KEY_0_TOKEN",
                 "XGIT_CONFIG_KEY_0", "git_config_key_0x"):
        assert client.env_denied(name), name
    doc = (CLIENT.parents[3] / "docs" / "operations" / "agent-orchestrator-adopt-lane.md").read_text()
    for mark in client.DENIED_ENV_MARKS:
        assert f"`{mark}`" in doc, mark


def test_the_child_sees_no_credential_and_gits_own_configuration_only(lane):
    assert dict(client.GIT_QUIET_CONFIG) == QUIET_GIT
    lane.behave(final="ADOPT_RESULT: stopped attempts=0: nothing")
    lane.run(XDG_RUNTIME_DIR="/run/user/501")
    report = lane.report()
    env = report["env"]
    assert not any(client.env_denied(name) for name in env)
    for name in ("AGENT_ORCHESTRATOR_BEARER_TOKEN", "GH_TOKEN", "GITHUB_TOKEN", "OPENAI_API_KEY",
                 "SSH_AUTH_SOCK", "UNITARES_GITHUB_APP_PRIVATE_KEY_PATH", "XDG_RUNTIME_DIR",
                 "UNITARES_CLIENT_SESSION_ID", "ADOPT_RUN_DIR", "ADOPT_STATE_DIR",
                 "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES"):
        assert name not in env
    assert "bearer" not in env.values()
    assert env["GIT_CONFIG_GLOBAL"] == os.devnull and env["GIT_CONFIG_NOSYSTEM"] == "1"
    assert env["GIT_TERMINAL_PROMPT"] == "0"
    assert env["GIT_AUTHOR_NAME"] == env["GIT_COMMITTER_NAME"] == "Operator Name"
    assert env["GIT_AUTHOR_EMAIL"] == "operator@example.invalid"
    # The shims and the private scratch sit in the run directory, never
    # under a temporary one.
    assert env["PATH"].split(os.pathsep)[0] == str(lane.run_dir / "bin")
    assert env["TMPDIR"] == str(lane.run_dir / "work" / "tmp")
    # Git is told not to gc, run maintenance or write a commit graph, in the
    # environment and in what codex hands the model's commands.
    assert _config_from(env) == QUIET_GIT
    overrides = [report["argv"][i + 1] for i, arg in enumerate(report["argv"]) if arg == "-c"]
    policy = {o.split("=", 1)[0].rsplit(".", 1)[1]: json.loads(o.split("=", 1)[1])
              for o in overrides if o.startswith("shell_environment_policy.set.GIT_CONFIG_")}
    assert _config_from(policy) == QUIET_GIT


# ---------- the shims ----------

def test_the_shims_refuse_publishing_and_pass_other_git_through(lane):
    lane.behave(shims=True, merge=True, commit=True, final=FIXED)
    code, result, _ = lane.run()
    shims = lane.report()["shims"]
    for refused in ("push", "push origin work", "-C . push", "-c alias.p=push p",
                    "--config-env alias.p=X p", "send-pack x", "http-push x", "shove",
                    "-calias.p=push p", "-cAlias.p=push p", "--config-env=alias.p=X p",
                    "-c core.pager=cat push", "--no-pager -C . --git-dir=.git push",
                    "elsewhere -C shove", "gh", "unitares-github"):
        assert shims[refused][0] == 3, refused
        assert "not available to the adopter" in shims[refused][1], refused
    assert shims["status --short"] == [0, ""] and shims["elsewhere -C status"] == [0, ""]
    assert shims["config --get gc.auto"] == [0, "0"]
    # The operator's global configuration is out of reach of the child's git.
    assert shims["config --get user.name"][0] != 0
    assert lane.report()["commit"][2] == [0, "Operator Name <operator@example.invalid>"]
    assert (code, result["status"]) == (0, "fixed")


def test_the_shim_needs_nothing_from_the_environment_and_imposes_its_configuration(lane, tmp_path):
    shim_dir = tmp_path / "shims"
    shim_dir.mkdir()
    directories = client.system_path(os.environ["PATH"])
    real = client.find_program("git", directories, "git")
    client.write_shims(str(shim_dir), real, client.find_program("python3", directories, "python"))
    text = (shim_dir / "git").read_text()
    assert repr(real) in text and "ADOPT_LANE_REAL_GIT" not in text
    bare = ["/usr/bin/env", "-i", f"PATH={shim_dir}:/usr/bin:/bin", f"HOME={lane.home}",
            "GIT_CONFIG_GLOBAL=/dev/null"]
    hostile = ["GIT_CONFIG_COUNT=2", "GIT_CONFIG_KEY_0=gc.auto", "GIT_CONFIG_VALUE_0=1",
               "GIT_CONFIG_KEY_1=alias.p", "GIT_CONFIG_VALUE_1=push",
               "ADOPT_LANE_REAL_GIT=/usr/bin/true"]

    def run(*args, extra=()):
        return subprocess.run([*bare, *extra, "git", *args], cwd=lane.repo, capture_output=True,
                              text=True)

    for extra in ([], hostile):
        assert (run("status", "--short", extra=extra).returncode, run("push", extra=extra)
                .returncode) == (0, 3)
        assert run("--version", extra=extra).stdout.startswith("git version")
        for key, value in QUIET_GIT.items():
            assert run("config", "--get", key, extra=extra).stdout.strip() == value, key
        assert run("config", "--get", "alias.p", extra=extra).returncode != 0


# ---------- the bundle and the result ----------

def _fetch(lane: Lane, tmp: Path) -> str:
    """What the broker does with the bundle: a fresh bare repository with the
    mirror as its alternate, and a checked fetch of the one ref."""
    verify = tmp / "verify.git"
    _sh("git", "init", "-q", "--bare", str(verify), cwd=tmp)
    (verify / "objects" / "info" / "alternates").write_text(f"{lane.mirror}/objects\n")
    _sh("git", "-c", "fetch.fsckObjects=true", "-c", "transfer.fsckObjects=true", "fetch",
        "--no-tags", "--no-write-fetch-head", str(lane.bundle),
        "refs/heads/work:refs/heads/candidate", cwd=verify)
    return _sh("git", "rev-parse", "refs/heads/candidate", cwd=verify)


def test_a_committed_fix_is_reported_fixed_with_a_bundle_the_broker_can_fetch(lane, tmp_path):
    lane.behave(merge=True, commit=True, final="I merged the base.\n\n" + FIXED)
    code, result, err = lane.run()
    assert code == 0, err
    assert result == {
        "schema": "cirwel.pr_adopt_result.v2", "status": "fixed",
        "reason": "merged the base and fixed the import", "attempts": 1,
        "model": client.CODEX_DEFAULT_MODEL, "family": "openai", "start_head": lane.start,
        "base_sha": lane.base,
    }
    assert lane.result.stat().st_mode & 0o777 == 0o600
    assert sorted(path.name for path in lane.run_dir.iterdir()) == [
        "bin", "facts.json", "out.bundle", "repo", "result.json", "work"]
    # The bundle: one ref, the branch. Its prerequisites are the head the
    # run started from and the base it merged, both excluded by commit id
    # and both in the mirror; nothing from the base's own history.
    header = lane.bundle.read_bytes().split(b"\n\n", 1)[0].decode().splitlines()
    assert header[0] == "# v2 git bundle"
    needs = [line.split()[0][1:] for line in header[1:] if line.startswith("-")]
    assert sorted(needs) == sorted([lane.start, lane.base])
    assert [line for line in header[1:] if not line.startswith("-")] == [
        f"{lane.head()} refs/heads/work"]
    assert _fetch(lane, Path(os.path.realpath(tmp_path))) == lane.head() != lane.start
    # It was made inside the run's sandbox profile, in the child's environment.
    made = [entry for entry in lane.sandboxed() if "bundle" in entry["cmd"]]
    assert len(made) == 1 and made[0]["cwd"] == str(lane.repo)
    assert made[0]["cmd"][1:] == ["bundle", "create", "-", "refs/heads/work", f"^{lane.start}",
                                  f"^{lane.base}", "--"]
    assert made[0]["env"] == lane.report()["env"]
    # And nothing was added to the mirror.
    assert _sh("git", "cat-file", "-t", lane.start, cwd=lane.mirror) == "commit"
    assert subprocess.run(["git", "cat-file", "-e", lane.head()], cwd=lane.mirror,
                          env={"PATH": os.environ["PATH"], **GIT_AS},
                          capture_output=True).returncode != 0


def test_no_git_runs_outside_the_sandbox_once_the_model_has_started(lane, monkeypatch):
    # Every process the client starts is seen here, whichever helper starts
    # it. Once the model's own process has been started, a git may only be
    # started through the sandbox command.
    lane.behave(merge=True, commit=True, final=FIXED)
    cli = str(lane.bin / "cli")
    started: list[list[str]] = []
    real_popen = subprocess.Popen

    class Watched(real_popen):
        def __init__(self, args, *rest, **kwargs):
            started.append([str(arg) for arg in args])
            super().__init__(args, *rest, **kwargs)

    monkeypatch.setattr(client.subprocess, "Popen", Watched)
    _, result, _ = lane.run()
    monkeypatch.undo()
    assert result["status"] == "fixed"
    model = next(i for i, argv in enumerate(started) if argv[:2] == [cli, "exec"])
    before, after = started[:model], started[model + 1:]

    def is_git(argv: list[str]) -> bool:
        return os.path.basename(argv[0]) == "git"

    # The watch works: the preflight's git queries are seen before the model.
    assert [argv for argv in before if is_git(argv)]
    assert [argv for argv in after if is_git(argv)] == []
    # And the one git afterwards is the bundle, behind the sandbox command.
    sandboxed = [argv for argv in after if argv[:2] == [cli, "sandbox"]]
    assert len(sandboxed) == 1
    inner = sandboxed[0][sandboxed[0].index("--") + 1:]
    assert is_git(inner) and inner[1:3] == ["bundle", "create"]


def test_output_is_kept_in_bounded_pieces_whatever_its_line_lengths(monkeypatch):
    monkeypatch.setattr(client, "TAIL_BYTES", 10_000)
    import collections
    # One line, far over the cap, with no newline anywhere.
    stream, sink, tail = io.StringIO("x" * 1_000_000 + "THE-END"), io.StringIO(), collections.deque()
    client._drain(stream, sink, tail)
    kept = "".join(tail)
    assert len(kept) <= 10_000 + client.DRAIN_CHUNK and kept.endswith("THE-END")
    assert max(len(piece) for piece in tail) <= client.DRAIN_CHUNK
    assert len(sink.getvalue()) == 1_000_007  # all of it still passes through


def test_a_very_long_line_from_the_cli_does_not_break_the_run(lane):
    lane.behave(stderr="y" * 3_000_000, final="ADOPT_RESULT: stopped attempts=0: nothing")
    code, result, _ = lane.run()
    assert (code, result["status"]) == (0, "stopped")


def test_fixed_without_a_new_commit_is_an_error(lane):
    lane.behave(final="ADOPT_RESULT: fixed attempts=1: all good")
    code, result, _ = lane.run()
    assert code == client.EXIT_ERROR and result["status"] == "error"
    assert "no bundle" in result["reason"] and result["attempts"] == 1
    assert not lane.bundle.exists() and not list(lane.run_dir.glob("*.partial"))


@pytest.mark.parametrize("how, why", [("fail", "git bundle exited 1"), ("big", "is over"),
                                      ("slow", "did not finish")])
def test_a_bundle_that_fails_is_too_big_or_too_slow_is_no_bundle(lane, monkeypatch, how, why):
    monkeypatch.setattr(client, "BUNDLE_MAX_BYTES", 100_000)
    monkeypatch.setattr(client, "BUNDLE_TIMEOUT_S", 1.5)
    lane.behave(merge=True, commit=True, bundle=how, final=FIXED)
    began = time.monotonic()
    code, result, _ = lane.run()
    assert time.monotonic() - began < 25
    assert code == client.EXIT_ERROR and result["status"] == "error"
    assert "no bundle" in result["reason"] and why in result["reason"]
    assert not lane.bundle.exists() and not list(lane.run_dir.glob("*.partial"))


@pytest.mark.parametrize("said", ["stopped", "no_change_needed"])
def test_no_bundle_is_made_when_the_model_did_not_report_fixed(lane, said):
    lane.behave(merge=True, commit=True, final=f"ADOPT_RESULT: {said} attempts=2: because")
    code, result, _ = lane.run()
    assert (code, result["status"], result["attempts"], result["reason"]) == (0, said, 2, "because")
    assert not lane.bundle.exists()
    assert not [entry for entry in lane.sandboxed() if "bundle" in entry["cmd"]]


@pytest.mark.parametrize("final", [None, "", "All done, the branch is fixed.",
                                   "ADOPT_RESULT: merged", "ADOPT_RESULT: error: no",
                                   "ADOPT_RESULT: rate_limited", "the result is ADOPT_RESULT: fixed"])
def test_a_missing_result_line_is_an_error(lane, final):
    lane.behave(merge=True, commit=True, final=final)
    code, result, _ = lane.run()
    assert code == client.EXIT_ERROR
    assert result["status"] == "error" and "no ADOPT_RESULT line" in result["reason"]
    assert not lane.bundle.exists()


def test_the_last_result_line_wins_and_the_reason_is_bounded(lane):
    lane.behave(final="ADOPT_RESULT: fixed attempts=1: first\nmore\n"
                      "`ADOPT_RESULT: stopped attempts=7: " + "why\t" * 200 + "`")
    _, result, _ = lane.run()
    assert result["status"] == "stopped" and result["attempts"] == 2
    assert len(result["reason"]) <= client.REASON_MAX and "\t" not in result["reason"]
    lane.again()
    lane.behave(final="`ADOPT_RESULT: no_change_needed`")
    _, result, _ = lane.run()
    assert (result["status"], result["attempts"], result["reason"]) == (
        "no_change_needed", 0, "no change needed")


def test_a_result_line_in_the_stream_but_not_the_final_message_does_not_count(lane):
    lane.behave(commit=True, stderr="ADOPT_RESULT: fixed attempts=1: from a log", final="done")
    _, result, _ = lane.run()
    assert result["status"] == "error" and not lane.bundle.exists()


def test_the_deadline_stops_the_cli_and_still_writes_the_result(lane):
    lane.behave(commit=True, sleep=60, final=FIXED)
    began = time.monotonic()
    code, result, _ = lane.run(ADOPT_DEADLINE_S="1.5")
    assert time.monotonic() - began < 30
    assert code == client.EXIT_DEADLINE
    assert result["status"] == "error" and "deadline" in result["reason"]
    assert (result["start_head"], result["base_sha"]) == (lane.start, lane.base)
    assert not lane.bundle.exists()


@pytest.mark.parametrize("message", [
    "ERROR: You've hit your usage limit. Try again at 9:10 PM.",
    "429 Too Many Requests", "RESOURCE_EXHAUSTED: quota exceeded for model",
])
def test_an_early_death_with_a_quota_message_is_rate_limited(lane, message):
    lane.behave(exit=1, stderr=message)
    code, result, _ = lane.run()
    assert code == client.EXIT_RATE_LIMITED
    assert result["status"] == "rate_limited" and "usage limit" in result["reason"]


def test_other_early_and_late_deaths_are_errors(lane, monkeypatch):
    lane.behave(exit=3, stderr="panic: something else broke")
    code, result, _ = lane.run()
    assert code == client.EXIT_ERROR and result["status"] == "error"
    assert "exited 3" in result["reason"] and "something else broke" in result["reason"]
    monkeypatch.setattr(client, "RATE_LIMIT_WINDOW_S", 0.0)
    lane.again()
    lane.behave(exit=1, stderr="You've hit your usage limit.")
    code, result, _ = lane.run()
    assert code == client.EXIT_ERROR and result["status"] == "error"
    assert "usage limit" in result["reason"]


def test_a_quota_message_does_not_override_a_reported_result(lane):
    lane.behave(stderr="warning: approaching your usage limit",
                final="ADOPT_RESULT: stopped attempts=0: needs a decision")
    _, result, _ = lane.run()
    assert result["status"] == "stopped"


def test_an_exception_in_the_client_still_writes_an_error_result(lane, monkeypatch):
    def boom(*args, **kwargs):
        raise RuntimeError("secret detail")

    monkeypatch.setattr(client, "run_cli", boom)
    code, result, err = lane.run()
    assert code == client.EXIT_ERROR
    assert result["status"] == "error" and result["reason"] == "client exception: RuntimeError"
    assert result["start_head"] == lane.start
    assert result["model"] == client.CODEX_DEFAULT_MODEL and "RuntimeError" in err


def test_a_cli_that_cannot_start_writes_an_error_result(lane):
    cli = lane.bin / "broken"
    cli.write_text("#!/nonexistent/interpreter\n")
    cli.chmod(0o700)
    code, result, _ = lane.run(ADOPT_CLI=str(cli))
    assert result["status"] == "error" and code == client.EXIT_BAD_INPUT
    assert not hasattr(client, "EXIT_NO_CLI")


def test_writing_the_result_onto_a_directory_does_not_raise(lane):
    blocked = lane.run_dir / "taken"
    blocked.mkdir()
    assert client.write_result(str(blocked), {"status": "error"}) is False
    assert blocked.is_dir() and not list(lane.run_dir.glob(".result.*"))
    lane.result.write_text('{"status": "fixed", "stale": true}')
    lane.behave(final="ADOPT_RESULT: stopped attempts=0: nothing")
    _, result, _ = lane.run()
    assert result["status"] == "stopped" and "stale" not in result


# ---------- the client as a process of its own ----------

@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGINT])
def test_a_signal_stops_the_cli_and_writes_the_result(process_lane, sig):
    lane = process_lane
    lane.behave(commit=True, sleep=60, final=FIXED)
    proc = subprocess.Popen(_launch(lane), env=lane.environ(),
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    deadline = time.monotonic() + 30
    while not lane.started() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert lane.started()
    proc.send_signal(sig)
    assert proc.wait(timeout=40) == 128 + sig
    result = json.loads(lane.result.read_text())
    assert result["status"] == "error"
    assert result["reason"] == ("the client was terminated" if sig == signal.SIGTERM
                                else "the client was interrupted")
    assert result["start_head"] == lane.start and not lane.bundle.exists()


def test_the_client_runs_isolated_as_the_profile_starts_it(process_lane, tmp_path):
    lane = process_lane
    lane.behave(merge=True, commit=True, final=FIXED)
    proc = subprocess.run(_launch(lane), env=lane.environ(),
                          capture_output=True, text=True, timeout=120)
    assert proc.returncode == 0, proc.stderr
    assert json.loads(lane.result.read_text())["status"] == "fixed"
    assert _fetch(lane, Path(os.path.realpath(tmp_path))) == lane.head()


# ---------- what the run leaves running ----------

def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    # A killed child of an exited parent is reaped by init; one of ours shows
    # as a zombie until then.
    state = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True)
    return bool(state.stdout.strip()) and not state.stdout.strip().startswith("Z")


def test_processes_the_run_left_behind_are_killed_and_older_ones_spared(lane):
    # An editor the operator opened there a moment ago is not the run's,
    # however young it is: only what appeared during the run can be.
    older = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"],
                             cwd=lane.repo, start_new_session=True)
    try:
        lane.behave(merge=True, commit=True, orphans=True, final=FIXED)
        code, result, _ = lane.run()
        assert (code, result["status"]) == (0, "fixed")
        deadline = time.monotonic() + 10
        pids = lane.report()["orphans"]
        while any(_alive(pid) for pid in pids) and time.monotonic() < deadline:
            time.sleep(0.1)
        assert [pid for pid in pids if _alive(pid)] == [] and older.poll() is None
    finally:
        older.kill()
        older.wait()


def test_only_processes_that_appeared_during_the_run_qualify(monkeypatch):
    table = [
        {"pid": 11, "age": 2.0, "text": "vim notes", "exe": "/usr/bin/vim", "cwd": "/run/repo"},
        {"pid": 12, "age": 2.0, "text": "sleep 9", "exe": "/bin/sleep", "cwd": "/run/repo"},
        {"pid": 13, "age": 2.0, "text": "sleep 9", "exe": "/bin/sleep", "cwd": "/elsewhere"},
        {"pid": 14, "age": 2.0, "text": "x /run/work/bin/tool", "exe": "x", "cwd": "/"},
        {"pid": 15, "age": 2.0, "text": "/run/repo/bin/server", "exe": "/run/repo/bin/server",
         "cwd": "/"},
    ]
    monkeypatch.setattr(client, "_processes", lambda: table)
    monkeypatch.setattr(client.os, "getsid", lambda pid: 99)
    assert client.survivors(1, "/run/work", "/run/repo", before={11, 14}) == [12, 15]
    # Without a snapshot nothing can be told from an older process by its
    # command line, executable or working directory: only the CLI's own
    # session is the run's.
    assert client.survivors(1, "/run/work", "/run/repo", before=None) == []
    monkeypatch.setattr(client.os, "getsid", lambda pid: 1 if pid == 13 else 99)
    assert client.survivors(1, "/run/work", "/run/repo", before=None) == [13]


def test_a_failing_sweep_changes_nothing(lane, monkeypatch):
    def boom():
        raise RuntimeError("no process table")

    monkeypatch.setattr(client, "_processes", boom)
    lane.behave(merge=True, commit=True, final=FIXED)
    _, result, _ = lane.run()
    assert result["status"] == "fixed"


# ---------- the brief ----------

def test_the_shipped_brief_is_usable_and_names_the_result_line():
    path = CLIENT.parents[3] / "docs" / "operations" / "adopt-lane-brief.md"
    text = path.read_text(encoding="utf-8")
    assert 0 < len(text.encode()) < client.BRIEF_MAX_BYTES
    for status in ("fixed", "no_change_needed", "stopped"):
        line = next(line for line in text.splitlines()
                    if line.startswith(f"ADOPT_RESULT: {status}"))
        filled = line.replace("<0, 1 or 2>", "2")
        assert client.parse_result_line(filled)[:2] == (status, 0 if "=0" in line else 2)
    example = next(line for line in text.splitlines() if "attempts=1:" in line)
    assert client.parse_result_line(example)[:2] == ("fixed", 1)
    assert "log_tail" in text and "never rebase" in text.lower()
    # It claims no authority of its own, and has the model check the facts file.
    assert '"schema": "cirwel.pr_adopt_facts.v1"' in text
    assert "standing permission" not in text
    # The broker accepts at most a merge of the base and one commit after it.
    assert "one commit" in text and "ADOPT_DIR" not in text and "worktree" not in text
    # A tool that lives under the home directory is not there for the run.
    assert "cannot be run here" in text


def test_a_brief_others_can_write_is_refused(lane):
    lane.brief.chmod(0o666)
    _, result, _ = lane.run()
    assert result["status"] == "error" and "writable by group or others" in result["reason"]
