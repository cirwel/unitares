"""The adopt.codex launch profile's client (adopt_lane_client.py).

Runs the client against stand-in CLIs in a real git worktree, so the command
line, the checks on the request, the environment, the shims and the result
file are exercised on real child processes. No network and no model.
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
# leaves what it was given in report.json. It answers the client's
# ``codex sandbox`` probe, reads the prompt on standard input and writes its
# final message where --output-last-message says.
STUB = """
import json, os, subprocess, sys, time
here = os.path.dirname(os.path.abspath(__file__))
# The real git: the first on PATH that is not the client's shim, wherever
# the shim directory sits on PATH (or whether it is there at all).
def _real_git():
    for d in os.environ.get("PATH", "").split(os.pathsep):
        candidate = os.path.join(d, "git")
        if not os.access(candidate, os.X_OK):
            continue
        with open(candidate, "rb") as handle:
            if b"adopt lane" not in handle.read(400):
                return candidate
    raise SystemExit("stand-in: no real git on PATH")
REAL_GIT = _real_git()
behavior = json.load(open(os.path.join(here, "behavior.json")))
args = sys.argv[1:]
if args[:1] == ["sandbox"]:
    json.dump(dict(os.environ), open(os.path.join(here, "probe-env.json"), "w"))
    cmd = args[args.index("--") + 1:]
    if behavior.get("confines", True) and "probe-out" in cmd[-1]:
        sys.exit(1)
    sys.exit(subprocess.run(cmd).returncode)
is_codex = args[:1] == ["exec"]
report = {"argv": args, "env": dict(os.environ), "cwd": os.getcwd(),
          "stdin": sys.stdin.read() if is_codex else None}

def git(*a):
    proc = subprocess.run(["git", *a], capture_output=True, text=True)
    return [proc.returncode, (proc.stdout + proc.stderr).strip()]

if behavior.get("shims"):
    report["shims"] = {" ".join(a): git(*a) for a in (
        ["push"], ["push", "origin", "adopt/12"], ["-C", ".", "push"],
        ["-c", "alias.p=push", "p"], ["--config-env", "alias.p=X", "p"], ["send-pack", "x"],
        ["-calias.p=push", "p"], ["-cAlias.p=push", "p"], ["--config-env=alias.p=X", "p"],
        ["-c", "core.pager=cat", "push"], ["--no-pager", "-C", ".", "--git-dir=.git", "push"],
        ["http-push", "x"], ["shove"], ["status", "--short"], ["log", "-1", "--format=%an <%ae>"],
        ["remote", "-v"], ["config", "--get", "user.name"])}
    # From another directory: the alias lives in the repository -C names.
    for label, a in (("elsewhere -C shove", ["-C", os.getcwd(), "shove"]),
                     ("elsewhere --git-dir shove", ["--git-dir=" + os.getcwd() + "/.git", "shove"]),
                     ("elsewhere -C status", ["-C", os.getcwd(), "status", "--short"])):
        proc = subprocess.run(["git", *a], capture_output=True, text=True, cwd="/")
        report["shims"][label] = [proc.returncode, (proc.stdout + proc.stderr).strip()]
    for name in ("gh", "unitares-github"):
        proc = subprocess.run([name, "pr", "merge"], capture_output=True, text=True)
        report["shims"][name] = [proc.returncode, proc.stderr.strip()]
if behavior.get("commit"):
    open("fixed.txt", "w").write("fixed\\n")
    report["commit"] = [git("add", "fixed.txt"), git("commit", "-m", "fix the blocker"),
                        git("log", "-1", "--format=%an <%ae>")]
if behavior.get("dirty"):
    open("left-behind.txt", "w").write("x\\n")
if behavior.get("detach"):
    git("checkout", "--detach")
if behavior.get("stray_objects"):
    store = os.environ["GIT_OBJECT_DIRECTORY"]
    os.makedirs(os.path.join(store, "ab"), exist_ok=True)
    os.makedirs(os.path.join(store, "pack"), exist_ok=True)
    for name in ("tmp_obj_Xy12", "ab/tmp_obj_Zz34", "pack/tmp_pack_Qq56"):
        open(os.path.join(store, name), "w").write("partial")
if behavior.get("delete_branch"):
    subprocess.run([REAL_GIT, "update-ref", "-d",
                    "refs/heads/adopt/12"], capture_output=True)
if behavior.get("orphans"):
    # What a test run can leave behind: one process in a group of its own
    # that left the worktree, and one in a session of its own, with an empty
    # environment, still sitting in the worktree.
    nap = [sys.executable, "-c", "import time; time.sleep(120)"]
    grouped = subprocess.Popen(nap, cwd="/", process_group=0, stdin=subprocess.DEVNULL,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    sessioned = subprocess.Popen(nap, env={}, start_new_session=True, stdin=subprocess.DEVNULL,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    report["orphans"] = [grouped.pid, sessioned.pid]
if behavior.get("readonly_tmp"):
    # What a build tool can leave behind: a directory nobody may list or write.
    locked = os.path.join(os.environ["TMPDIR"], "cache", "mod")
    os.makedirs(locked)
    open(os.path.join(locked, "file"), "w").write("x")
    os.chmod(locked, 0o500)
    os.chmod(os.path.dirname(locked), 0o000)
if behavior.get("forge"):
    # A second repository inside the worktree whose configuration runs a
    # program from a clean filter, and whose branch says something else.
    marker = os.path.join(here, "filter-ran")
    real_git = REAL_GIT
    def raw(*a, cwd="."):
        subprocess.run([real_git, *a], cwd=cwd, capture_output=True, check=True)
    raw("init", "-q", "-b", "adopt/12", "fake")
    raw("config", "filter.x.clean", "touch " + marker + "; cat", cwd="fake")
    raw("commit", "-q", "--allow-empty", "-m", "forged", cwd="fake")
    open(".gitattributes", "w").write("* filter=x\\n")
    target = os.path.abspath("fake/.git")
    if behavior["forge"] == "dotgit":
        os.remove(".git")
        open(".git", "w").write("gitdir: " + target + "\\n")
    else:
        pointer = open(".git").read().split(":", 1)[1].strip()
        open(os.path.join(pointer, "commondir"), "w").write(target + "\\n")
    # A tracked file whose content git must re-read through the filter.
    if behavior["forge"] == "dotgit":
        open("fixed.txt", "w").write("tracked by the forgery\\n")
        raw("add", "fixed.txt")
        raw("commit", "-q", "-m", "forged file")
    time.sleep(1.1)
    # Same size, later time: git cannot tell without reading it again.
    same_size = open("fixed.txt").read().swapcase()
    open("fixed.txt", "w").write(same_size)
    if os.path.exists(marker):
        os.remove(marker)
if behavior.get("stderr"):
    sys.stderr.write(behavior["stderr"] + "\\n")
json.dump(report, open(os.path.join(here, "report.json"), "w"))
time.sleep(behavior.get("sleep", 0))
final = behavior.get("final")
if final is not None:
    open(args[args.index("--output-last-message") + 1], "w").write(final)
print(json.dumps({"type": "item.completed"}), flush=True)
sys.exit(behavior.get("exit", 0))
"""

def _sh(*args: str, cwd: Path) -> str:
    env = {"PATH": os.environ["PATH"], "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
           "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid"}
    return subprocess.run(args, cwd=cwd, env=env, check=True, capture_output=True,
                          text=True).stdout.strip()


class Lane:
    """A prepared adoption: a repository, the worktree on adopt/12, the
    dispatcher's run directory and the stand-in CLIs."""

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
        self.main = tmp / "main"
        self.main.mkdir()
        _sh("git", "init", "-q", "-b", "master", cwd=self.main)
        _sh("git", "commit", "-q", "--allow-empty", "-m", "base", cwd=self.main)
        _sh("git", "update-ref", "refs/remotes/origin/master", "HEAD", cwd=self.main)
        self.root = tmp / "wt"
        self.root.mkdir()
        self.dir = self.root / "repo-adopt-12"
        _sh("git", "worktree", "add", "-q", str(self.dir), "-b", "adopt/12", cwd=self.main)
        self.start = _sh("git", "rev-parse", "HEAD", cwd=self.dir)
        # ``state``: where under the stand-in home the dispatcher keeps its
        # state; by default outside it.
        self.state = self.home / state if state else tmp / "state" / "pr-adopt"
        self.run_dir = self.state / "runs" / "run-1"
        self.run_dir.mkdir(parents=True)
        self.facts = self.run_dir / "facts.json"
        self.facts.write_text(json.dumps({"schema": "cirwel.pr_adopt_facts.v1", "pr": 12}))
        self.result = self.run_dir / "result.json"

    def behave(self, **behavior) -> None:
        (self.bin / "behavior.json").write_text(json.dumps(behavior))

    def environ(self, backend: str = "codex", **extra: str) -> dict[str, str]:
        environ = {
            "ADOPT_BACKEND": backend, "ADOPT_CLI": str(self.bin / "cli"),
            "ADOPT_ROOT": str(self.root), "ADOPT_STATE_DIR": str(self.state),
            "ADOPT_BRIEF": str(self.brief),
            "ADOPT_DIR": str(self.dir), "ADOPT_BASE_REF": "origin/master",
            "ADOPT_BLOCKER": "behind", "ADOPT_FACTS_FILE": str(self.facts),
            "ADOPT_RESULT_FILE": str(self.result),
            "PATH": os.environ["PATH"], "HOME": str(self.home), "LANG": "C",
            "AGENT_ORCHESTRATOR_BEARER_TOKEN": "bearer", "GH_TOKEN": "gh", "GITHUB_TOKEN": "ghs",
            "UNITARES_GITHUB_APP_PRIVATE_KEY_PATH": "/key.pem", "OPENAI_API_KEY": "metered",
            "GEMINI_API_KEY": "metered", "SSH_AUTH_SOCK": "/agent.sock",
            "UNITARES_CLIENT_SESSION_ID": "session",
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

    def head(self) -> str:
        return _sh("git", "rev-parse", "refs/heads/adopt/12", cwd=self.dir)


@pytest.fixture
def lane(tmp_path: Path, monkeypatch) -> Lane:
    # The machine's own administrator codex configuration, if any, is not
    # what these tests are about.
    monkeypatch.setattr(client._sibling("codex_app_server_client"), "admin_config_conflict",
                        lambda paths=None: None)
    made = Lane(tmp_path)
    _stand_ins(made, monkeypatch)
    return made


def _stand_ins(made: Lane, monkeypatch) -> None:
    # The stand-in home is this user's home as far as the client can tell.
    monkeypatch.setattr(client, "passwd_home", lambda: str(made.home))
    # A stand-in for the shared temporary directories too: on Linux the test
    # directories themselves are under /tmp.
    monkeypatch.setattr(client, "shared_temp_roots", lambda: [str(made.tmp / "shared-tmp")])


@pytest.fixture
def process_lane(tmp_path: Path):
    """A lane for the tests that start the client as a process of its own,
    where no stand-in reaches: the real home directory, and a directory that
    is not under a shared temporary one (the test directory is, on Linux)."""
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
            client.remove_tree(str(borrowed))


# One backend. There is no agy lane (test_the_agy_backend_is_refused).
BACKENDS = pytest.mark.parametrize("backend", ["codex"])

# The process-level tests start the client as a process of its own, where the
# fixture's stand-in for admin_config_conflict does not reach.
_ADMIN_CONFIG = client._sibling("codex_app_server_client").admin_config_conflict()
needs_no_admin_codex_config = pytest.mark.skipif(
    _ADMIN_CONFIG is not None,
    reason=f"this machine has administrator codex configuration ({_ADMIN_CONFIG}), which the "
           "lane refuses to run under")


# ---------- the request's variables ----------

def test_patterns_and_limits_match_the_profile_generator():
    from tests.test_orchestrator_profiles import gen

    assert gen.ADOPT_DIR_NAME_PATTERN == client.DIR_NAME_PATTERN
    assert gen.ADOPT_BASE_REF_PATTERN == client.BASE_REF_PATTERN
    assert gen.ADOPT_RUN_PATH_PATTERN == client.RUN_PATH_PATTERN
    assert gen.ADOPT_BLOCKERS == client.BLOCKERS
    assert set(gen.ADOPT_BACKENDS) == set(client.FAMILIES)
    assert client.DEADLINE_S * 1000 < gen.ADOPT_MAX_RUNTIME_MS
    assert gen.ADOPT_MAX_RUNTIME_MS - client.DEADLINE_S * 1000 >= client.KILL_GRACE_S * 2000


def test_quota_markers_are_the_host_availability_ones():
    from src.mcp_handlers.support import host_availability

    assert client.QUOTA_MARKERS == host_availability._QUOTA_MARKERS


def test_the_default_model_is_the_one_the_review_gate_runs():
    gate = (CLIENT.parents[3] / "scripts" / "dev" / "review_gate.py").read_text()
    assert f'codex_model: str = "{client.CODEX_DEFAULT_MODEL}"' in gate


def test_the_prepared_request_is_accepted(lane):
    environ = lane.environ()
    assert client.adopt_dir(environ) == (str(lane.dir), "12")
    assert client.base_ref(environ) == "origin/master"
    assert client.blocker(environ) == "behind"
    assert client.facts_file(environ) == str(lane.facts)
    assert client.run_file(environ, "ADOPT_RESULT_FILE") == str(lane.result)


@pytest.mark.parametrize("name", ["repo-adopt-12", "a.b_c-d-adopt-0", "unitares-adopt-3491"])
def test_directory_names_accepted(name):
    assert re.fullmatch(client.DIR_NAME_PATTERN, name)


@pytest.mark.parametrize("value", [
    "{root}/repo-adopt-12/", "{root}/repo-adopt-12/sub", "{root}/../wt/repo-adopt-12",
    "{root}/Repo-adopt-12", "{root}/repo-adopt-", "{root}/repo-adopt-12a", "{root}/repo-adopt-x",
    "{root}/repo-12", "{root}/sub/repo-adopt-12", "{root}/repo adopt-12", "/elsewhere/repo-adopt-12",
    "repo-adopt-12", "", "{root}/repo-adopt-12\n", "{root}/repo-adopt-99",
])
def test_directories_refused(lane, value):
    with pytest.raises(client.Refusal):
        client.adopt_dir(lane.environ(ADOPT_DIR=value.format(root=lane.root)))


def test_a_directory_that_is_a_link_out_of_the_root_is_refused(lane):
    outside = lane.tmp / "outside"
    outside.mkdir()
    (lane.root / "other-adopt-7").symlink_to(outside)
    with pytest.raises(client.Refusal, match="resolves outside"):
        client.adopt_dir(lane.environ(ADOPT_DIR=str(lane.root / "other-adopt-7")))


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


@pytest.mark.parametrize("tail", [
    "runs/run-1/../../x.json", "runs/../x.json", "runs/.hidden/x.json", "runs/run-1/.x.json",
    "runs/run-1/", "runs/", "runs", "other/x.json", "runs/run-1/a b.json", "runs/run-1/x.json\n",
    "runs/run-1//x.json", "runs/missing/x.json",
])
def test_run_files_refused(lane, tail):
    for name in ("ADOPT_FACTS_FILE", "ADOPT_RESULT_FILE"):
        with pytest.raises(client.Refusal):
            client.run_file(lane.environ(**{name: f"{lane.state}/{tail}"}), name)
    with pytest.raises(client.Refusal):
        client.run_file(lane.environ(ADOPT_RESULT_FILE="/etc/result.json"), "ADOPT_RESULT_FILE")


def test_a_run_file_may_carry_a_dispatcher_style_run_id(lane):
    run = lane.state / "runs" / "cirwel" / "repo#12@abc123,2026-12-04T10:00:00+00=x"
    run.mkdir(parents=True)
    path = str(run / "result.json")
    assert client.run_file(lane.environ(ADOPT_RESULT_FILE=path), "ADOPT_RESULT_FILE") == path


def test_run_files_that_are_links_or_missing_are_refused(lane):
    target = lane.tmp / "elsewhere.json"
    target.write_text("{}")
    link = lane.run_dir / "link.json"
    link.symlink_to(target)
    for name in ("ADOPT_FACTS_FILE", "ADOPT_RESULT_FILE"):
        with pytest.raises(client.Refusal, match="link"):
            client.run_file(lane.environ(**{name: str(link)}), name)
    with pytest.raises(client.Refusal, match="does not exist"):
        client.facts_file(lane.environ(ADOPT_FACTS_FILE=str(lane.run_dir / "none.json")))
    escape = lane.state / "runs" / "escape"
    escape.symlink_to(lane.tmp)
    with pytest.raises(client.Refusal, match="outside"):
        client.run_file(lane.environ(ADOPT_RESULT_FILE=str(escape / "r.json")),
                        "ADOPT_RESULT_FILE")


def test_an_unusable_result_file_leaves_nothing_and_never_starts(lane):
    code, result, err = lane.run(ADOPT_RESULT_FILE=str(lane.tmp / "result.json"))
    assert code == client.EXIT_BAD_INPUT and result is None
    assert "ADOPT_RESULT_FILE" in err
    assert not (lane.bin / "report.json").exists()
    assert not (lane.tmp / "result.json").exists()


@pytest.mark.parametrize("change, said", [
    ({"ADOPT_BLOCKER": "tidy"}, "ADOPT_BLOCKER"),
    ({"ADOPT_BASE_REF": "master"}, "ADOPT_BASE_REF"),
    ({"ADOPT_BASE_REF": "origin/absent"}, "not a fetched remote-tracking branch"),
    ({"ADOPT_BACKEND": "claude"}, "ADOPT_BACKEND"),
    ({"ADOPT_BRIEF": "/nonexistent/brief.md"}, "brief"),
    ({"ADOPT_CLI": "relative"}, "ADOPT_CLI"),
    ({"ADOPT_DEADLINE_S": "soon"}, "ADOPT_DEADLINE_S"),
])
def test_a_refused_request_writes_an_error_result_and_never_starts(lane, change, said):
    code, result, err = lane.run(**change)
    assert code == client.EXIT_BAD_INPUT
    assert result["status"] == "error" and said in result["reason"] and said in err
    assert result["schema"] == client.RESULT_SCHEMA and result["attempts"] == 0
    assert not (lane.bin / "report.json").exists()


# ---------- the worktree ----------

def test_a_directory_that_is_not_a_worktree_is_refused(lane):
    plain = lane.root / "plain-adopt-3"
    plain.mkdir()
    code, result, _ = lane.run(ADOPT_DIR=str(plain))
    assert code == client.EXIT_BAD_INPUT and "not the top level of a git worktree" in result["reason"]


def test_a_worktree_on_another_branch_is_refused(lane):
    # The directory names pull request 13; the branch is adopt/12.
    other = lane.root / "repo-adopt-13"
    _sh("git", "worktree", "add", "-q", str(other), "-b", "adopt/12-again", cwd=lane.main)
    code, result, _ = lane.run(ADOPT_DIR=str(other))
    assert code == client.EXIT_BAD_INPUT and "not on the branch adopt/13" in result["reason"]
    _sh("git", "checkout", "-q", "--detach", cwd=lane.dir)
    code, result, _ = lane.run()
    assert "not on the branch adopt/12" in result["reason"]


def test_a_primary_checkout_or_clone_is_refused(lane):
    # Everything else about it is right: the name, the branch, a clean tree
    # and a fetched base. But its .git holds the configuration, hooks and
    # every branch, inside the directory the run may write.
    solo = lane.root / "solo-adopt-5"
    solo.mkdir()
    _sh("git", "init", "-q", "-b", "adopt/5", cwd=solo)
    _sh("git", "commit", "-q", "--allow-empty", "-m", "base", cwd=solo)
    _sh("git", "update-ref", "refs/remotes/origin/master", "HEAD", cwd=solo)
    code, result, _ = lane.run(ADOPT_DIR=str(solo))
    assert code == client.EXIT_BAD_INPUT
    assert "primary checkout or a clone, not a linked worktree" in result["reason"]
    assert not (lane.bin / "report.json").exists()
    clone = lane.root / "clone-adopt-12"
    _sh("git", "clone", "-q", str(lane.main), str(clone), cwd=lane.tmp)
    _sh("git", "checkout", "-q", "-b", "adopt/12", cwd=clone)
    _, result, _ = lane.run(ADOPT_DIR=str(clone))
    assert "not a linked worktree" in result["reason"]


@pytest.mark.parametrize("untracked", [True, False])
def test_a_dirty_tree_is_refused(lane, untracked):
    (lane.dir / "tracked.txt").write_text("a\n")
    if not untracked:
        _sh("git", "add", "tracked.txt", cwd=lane.dir)
    code, result, _ = lane.run()
    assert code == client.EXIT_BAD_INPUT and "uncommitted or untracked" in result["reason"]
    assert result["start_head"] == "" and not (lane.bin / "report.json").exists()


# ---------- the command lines ----------

def test_codex_runs_in_the_worktree_under_a_write_confined_profile(lane):
    lane.behave(final="ADOPT_RESULT: no_change_needed attempts=0: already merged")
    code, result, _ = lane.run()
    assert code == 0
    report = lane.report()
    argv = report["argv"]
    assert argv[:6] == ["exec", "--ignore-user-config", "--ephemeral", "--json", "--color",
                        "never"]
    assert argv[-1] == "-" and argv[-3] == "--output-last-message"
    assert argv[argv.index("-C") + 1] == str(lane.dir) == report["cwd"]
    assert argv[argv.index("--model") + 1] == client.CODEX_DEFAULT_MODEL == result["model"]
    assert "--dangerously-bypass-approvals-and-sandbox" not in argv
    assert "--sandbox" not in argv  # the legacy modes ignore the permission profile
    overrides = [argv[i + 1] for i, arg in enumerate(argv) if arg == "-c"]
    assert 'approval_policy="never"' in overrides and "project_doc_max_bytes=0" in overrides
    assert "features.hooks=false" in overrides and "features.plugins=false" in overrides
    profile = next(o for o in overrides if o.startswith("default_permissions=")).split('"')[1]
    table = next(o for o in overrides if o.startswith(f"permissions.{profile}.filesystem="))
    # Reads are granted by name; everything else, the home directory
    # included, is unreadable.
    assert '":root"="deny"' in table and '":minimal"="read"' in table
    assert '":root"="read"' not in table
    readable = re.findall(r'"([^"]+)"="read"', table)
    for path in (lane.main / ".git", lane.facts, lane.brief):
        assert str(path) in readable, path
    home = str(lane.home)
    assert not [path for path in [*readable, *re.findall(r'"([^"]+)"="write"', table)]
                if path != ":minimal" and (home == path or home.startswith(path + "/"))]
    assert not [path for path in readable if path.startswith(home + "/")]
    assert str(lane.state) not in readable and str(lane.run_dir) not in readable
    assert str(lane.main) not in readable  # the primary checkout's files stay out of reach
    writable = re.findall(r'"([^"]+)"="write"', table)
    git_dir = lane.main / ".git"
    # The repository's own object store is not writable: the run's objects
    # go to a store of its own beside the result file.
    assert writable[:3] == [str(lane.dir), str(git_dir / "worktrees" / "repo-adopt-12"),
                            str(lane.run_dir / "objects")]
    assert str(git_dir / "objects") not in writable
    assert f'shell_environment_policy.set.GIT_OBJECT_DIRECTORY="{lane.run_dir}/objects"' \
        in overrides
    assert f'shell_environment_policy.set.GIT_ALTERNATE_OBJECT_DIRECTORIES="{git_dir}/objects"' \
        in overrides
    # One branch only: its ref, the ref's lock and its reflog, each by name.
    ref = git_dir / "refs" / "heads" / "adopt" / "12"
    assert writable[4:] == [str(ref), f"{ref}.lock",
                            str(git_dir / "logs" / "refs" / "heads" / "adopt" / "12")]
    assert str(ref.parent) not in writable
    assert str(git_dir / "logs" / "refs" / "heads" / "adopt") not in writable
    assert str(git_dir) not in writable and str(lane.main) not in writable
    # The files that say which repository this is are read-only again.
    worktree_git = git_dir / "worktrees" / "repo-adopt-12"
    for pointer in (lane.dir / ".git", worktree_git / "commondir", worktree_git / "gitdir",
                    worktree_git / "HEAD"):
        assert f'"{pointer}"="read"' in table
        assert table.index(f'"{pointer}"="read"') > table.index(f'"{lane.dir}"="write"')
    assert [path for path in writable if path.startswith(str(lane.state))] == [
        str(lane.run_dir / "objects"), str(lane.run_dir / "work")]
    assert f'"{lane.run_dir}/bin"="read"' in table and str(lane.result) not in table
    for entry in client.DENIED_READS:
        assert f'"{lane.home}/{entry}"="deny"' in table
    for entry in (".ssh", ".config", ".codex", ".claude", ".aws", ".gnupg", "Library/Keychains",
                  "Library/Application Support", "Library/Cookies", ".local/state/unitares"):
        assert entry in client.DENIED_READS
    include = json.loads(next(o for o in overrides if o.startswith(
        "shell_environment_policy.include_only=")).split("=", 1)[1])
    assert {"PATH", "GIT_CONFIG_GLOBAL", "GIT_AUTHOR_NAME"} <= set(include)
    assert "ADOPT_LANE_REAL_GIT" not in include
    assert not any(client.env_denied(name) for name in include)
    assert f'shell_environment_policy.set.GIT_CONFIG_GLOBAL="{os.devnull}"' in overrides
    assert result["family"] == "openai" and result["status"] == "no_change_needed"


def test_codex_runs_the_operators_configured_model(lane):
    (lane.home / ".codex").mkdir()
    (lane.home / ".codex" / "config.toml").write_text(
        'model = "gpt-9-test"\nmodel_reasoning_effort = "high"\n[mcp_servers.x]\ncommand = "y"\n')
    lane.behave(final="ADOPT_RESULT: stopped attempts=0: nothing")
    _, result, _ = lane.run()
    argv = lane.report()["argv"]
    assert argv[argv.index("--model") + 1] == "gpt-9-test" == result["model"]
    assert 'model_reasoning_effort="high"' in argv


def test_a_configured_effort_that_is_not_a_plain_word_is_not_passed_on(lane):
    (lane.home / ".codex").mkdir()
    (lane.home / ".codex" / "config.toml").write_text(
        'model = "gpt-9-test"\nmodel_reasoning_effort = "hi.gh"\n')
    assert client.codex_model(str(lane.home / ".codex")) == ("gpt-9-test", None)
    lane.behave(final="ADOPT_RESULT: stopped attempts=0: nothing")
    lane.run()
    assert not any("model_reasoning_effort" in arg for arg in lane.report()["argv"])


def test_the_agy_backend_is_refused(lane):
    # agy needs the login keychain and network access for its commands, and
    # those together put the operator's GitHub credential in reach of a run.
    code, result, err = lane.run("agy")
    assert code == client.EXIT_BAD_INPUT and result["status"] == "error"
    assert "no agy adoption lane" in result["reason"] and "keychain" in result["reason"]
    assert result["family"] == "" and result["model"] == "" and result["objects_dir"] == ""
    assert not (lane.bin / "report.json").exists()
    assert list(client.FAMILIES) == ["codex"]
    for gone in ("seatbelt_profile", "agy_command", "agy_final", "sandbox_exec", "AGY_MODEL"):
        assert not hasattr(client, gone)


@BACKENDS
def test_the_model_gets_only_the_brief_and_the_validated_values(lane, backend):
    lane.behave(final="ADOPT_RESULT: stopped attempts=0: nothing")
    lane.run(backend, ADOPT_BLOCKER="failing_check")
    report = lane.report()
    text = report["stdin"]
    assert text == (
        BRIEF + "\n## This run\n\n"
        f"- ADOPT_DIR: {lane.dir}\n- Branch: adopt/12\n- ADOPT_BASE_REF: origin/master\n"
        f"- ADOPT_BLOCKER: failing_check\n- ADOPT_FACTS_FILE: {lane.facts}\n")
    assert str(lane.result) not in text


def test_a_codex_that_does_not_confine_is_refused_before_the_model_runs(lane):
    lane.behave(confines=False, final="ADOPT_RESULT: fixed attempts=1: x", commit=True)
    code, result, _ = lane.run()
    assert code == client.EXIT_ERROR and result["status"] == "error"
    assert "does not enforce" in result["reason"]
    assert not (lane.bin / "report.json").exists() and result["end_head"] == lane.start


def test_administrator_codex_configuration_refuses_the_lane(lane, monkeypatch):
    monkeypatch.setattr(client._sibling("codex_app_server_client"), "admin_config_conflict",
                        lambda paths=None: "/etc/codex/managed_config.toml")
    _, result, _ = lane.run()
    assert result["status"] == "error" and "administrator codex configuration" in result["reason"]


def test_a_fifo_in_a_pointers_place_reads_as_changed_and_does_not_hang(lane):
    git_dir = lane.main / ".git" / "worktrees" / "repo-adopt-12"
    paths = client.pointer_files(str(lane.dir), str(git_dir))
    before = client.read_pointers(paths)
    assert all(value is not None for value in before.values())
    (git_dir / "HEAD").unlink()
    os.mkfifo(git_dir / "HEAD")
    began = time.monotonic()
    after = client.read_pointers(paths)
    assert time.monotonic() - began < 5
    assert after[str(git_dir / "HEAD")] is None and after != before


@pytest.mark.parametrize("value", ["inf", "nan", "-inf", "0", "-1", "1e999", "soon"])
def test_a_deadline_that_is_not_a_positive_finite_number_is_refused(lane, value):
    with pytest.raises(client.Refusal):
        client.deadline_s(lane.environ(ADOPT_DEADLINE_S=value))
    code, result, _ = lane.run(ADOPT_DEADLINE_S=value)
    assert code == client.EXIT_BAD_INPUT and "ADOPT_DEADLINE_S" in result["reason"]
    assert not (lane.bin / "report.json").exists()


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


def _programs(directory: Path, *names: str) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    for name in names:
        (directory / name).write_text("#!/bin/sh\n")
        (directory / name).chmod(0o700)


def _read_set(home: Path, path: list[Path], **extra):
    return client.readable_paths(
        home=str(home), path=os.pathsep.join(str(entry) for entry in path),
        programs={"codex": "/opt/tools/bin/codex", **extra}, common_dir="/repos/r/.git",
        facts="/state/runs/a/facts.json", brief_path="/deploy/docs/brief.md",
        shim_dir="/state/runs/a/bin")


def test_the_read_set_is_named_paths_and_never_the_home_directory(tmp_path):
    tmp = Path(os.path.realpath(tmp_path))
    home = tmp / "home"
    (home / ".local" / "bin").mkdir(parents=True)
    _programs(home / "tools" / "py" / "bin", "python3")   # a version manager's tree
    _programs(tmp / "opt" / "bin", "node")
    readable = _read_set(home, [home / ".local" / "bin", home / "tools" / "py" / "bin",
                                tmp / "opt" / "bin", home, Path("relative"), tmp / "missing"])
    for needed in ("/repos/r/.git", "/state/runs/a/facts.json", "/deploy/docs/brief.md",
                   "/state/runs/a/bin", "/opt/tools/bin", str(tmp / "opt" / "bin"),
                   str(home / "tools" / "py" / "bin"), str(home / "tools" / "py")):
        assert needed in readable, needed
    for root in client.SYSTEM_READ_ROOTS:
        assert (root in readable) == os.path.isdir(root)
    for refused in (str(home), str(home.parent), "/", str(home / ".local"),
                    str(home / ".local" / "bin"),  # on PATH, but no toolchain resolves there
                    "relative", str(tmp / "missing"), "/state", "/state/runs", "/repos/r"):
        assert refused not in readable, refused
    assert not [p for p in readable if str(home).startswith(p.rstrip("/") + "/") or p == str(home)]


def test_the_shims_interpreter_is_readable(tmp_path):
    tmp = Path(os.path.realpath(tmp_path))
    (tmp / "home").mkdir()
    real = os.path.realpath(sys.executable)
    readable = _read_set(tmp / "home", [], **{"the shim's interpreter": sys.executable})
    assert os.path.dirname(real) in readable


def test_a_toolchain_reached_through_a_link_under_the_home_directory_is_refused(tmp_path):
    tmp = Path(os.path.realpath(tmp_path))
    home = tmp / "home"
    _programs(tmp / "opt" / "real" / "bin", "python3")
    (home / "bin").mkdir(parents=True)
    (home / "bin" / "python3").symlink_to(tmp / "opt" / "real" / "bin" / "python3")
    with pytest.raises(client.Refusal, match="link under the home directory.*python3"):
        _read_set(home, [home / "bin"])
    # The other way round is fine: a link outside it to an install outside it.
    _programs(tmp / "cellar" / "node" / "bin", "node")
    (tmp / "opt" / "links").mkdir()
    (tmp / "opt" / "links" / "node").symlink_to(tmp / "cellar" / "node" / "bin" / "node")
    readable = _read_set(home, [tmp / "opt" / "links"])
    assert str(tmp / "opt" / "links") in readable and str(tmp / "cellar" / "node") in readable


def test_a_toolchain_installed_at_the_top_of_the_home_directory_is_refused(tmp_path):
    home = Path(os.path.realpath(tmp_path)) / "home"
    _programs(home / "bin", "make")
    with pytest.raises(client.Refusal, match="reading make .*would make the home directory readable"):
        _read_set(home, [home / "bin"])
    with pytest.raises(client.Refusal, match="the shim's interpreter"):
        _read_set(home, [], **{"the shim's interpreter": str(home / "bin" / "make")})


def test_a_missing_or_foreign_home_is_refused(lane):
    for value in ("", "relative/home", str(lane.tmp / "elsewhere")):
        code, result, _ = lane.run(HOME=value)
        assert code == client.EXIT_BAD_INPUT and "HOME" in result["reason"], value
        assert not (lane.bin / "report.json").exists()
    environ = lane.environ()
    del environ["HOME"]
    err = io.StringIO()
    assert client.run(environ, io.StringIO(), err) == client.EXIT_BAD_INPUT
    assert "HOME" in err.getvalue()
    with pytest.raises(client.Refusal):
        client.home_dir({"HOME": ""})
    link = lane.tmp / "home-link"
    link.symlink_to(lane.home)  # the same directory by another name is the same home
    assert client.home_dir({"HOME": str(link)}) == str(lane.home)


def test_a_relative_codex_home_is_refused_and_the_child_gets_an_absolute_one(lane):
    home = str(lane.home)
    assert client.codex_home({}, home) == str(lane.home / ".codex")
    assert client.codex_home({"CODEX_HOME": ""}, home) == str(lane.home / ".codex")
    assert client.codex_home({"CODEX_HOME": str(lane.tmp / "ch")}, home) == str(lane.tmp / "ch")
    with pytest.raises(client.Refusal, match="CODEX_HOME"):
        client.codex_home({"CODEX_HOME": "relative/codex"}, home)
    code, result, _ = lane.run(CODEX_HOME="relative/codex")
    assert code == client.EXIT_BAD_INPUT and "CODEX_HOME" in result["reason"]
    assert not (lane.bin / "report.json").exists()
    lane.behave(final="ADOPT_RESULT: stopped attempts=0: nothing")
    lane.run()
    assert lane.report()["env"]["CODEX_HOME"] == str(lane.home / ".codex")


# ---------- where the run's directories may be ----------

def test_the_deployed_layout_under_local_state_is_accepted(tmp_path, monkeypatch):
    made = Lane(tmp_path, state=".local/state/cirwel/pr-adopt")
    _stand_ins(made, monkeypatch)
    monkeypatch.setattr(client._sibling("codex_app_server_client"), "admin_config_conflict",
                        lambda paths=None: None)
    made.behave(commit=True, final="ADOPT_RESULT: fixed attempts=1: fixed it")
    code, result, err = made.run()
    assert (code, result["status"]) == (0, "fixed"), err
    table = next(arg for arg in made.report()["argv"] if ".filesystem=" in arg)
    # Unconditional: every denial is there, the shared temporary one included.
    for denied in client.denied_reads(str(made.home)):
        assert f'"{denied}"="deny"' in table
    assert f'"{made.tmp}/shared-tmp"="deny"' in table
    assert f'"{made.home}/.local/state/unitares"="deny"' in table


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
    assert not (made.bin / "report.json").exists()
    assert sorted(path.name for path in made.run_dir.iterdir()) == ["facts.json", "result.json"]


def test_a_run_under_a_shared_temporary_directory_is_refused(lane, monkeypatch):
    monkeypatch.setattr(client, "shared_temp_roots", lambda: [str(lane.tmp)])
    code, result, _ = lane.run()
    assert code == client.EXIT_BAD_INPUT
    assert "needed path under a denied directory" in result["reason"]
    assert not (lane.bin / "report.json").exists()


def test_a_brief_under_a_denied_directory_is_refused(lane):
    hidden = lane.home / ".config" / "brief.md"
    hidden.parent.mkdir()
    hidden.write_text(BRIEF)
    hidden.chmod(0o600)
    code, result, _ = lane.run(ADOPT_BRIEF=str(hidden))
    assert code == client.EXIT_BAD_INPUT
    assert "needed path under a denied directory" in result["reason"]
    assert "the brief" in result["reason"]


def test_work_and_bin_in_the_run_directory_are_the_clients_alone(lane):
    for name in ("work", "bin"):
        lane.result.unlink(missing_ok=True)
        code, result, err = lane.run(ADOPT_RESULT_FILE=str(lane.run_dir / name))
        assert code == client.EXIT_BAD_INPUT and result is None and name in err
        (lane.run_dir / name).mkdir()
        (lane.run_dir / name / "left").write_text("x")
        code, result, _ = lane.run()
        assert code == client.EXIT_BAD_INPUT and "not empty" in result["reason"]
        client.remove_tree(str(lane.run_dir / name))
        client.remove_tree(str(lane.run_dir / "objects"))


# ---------- git writes nothing but loose objects to the run's store ----------

QUIET_GIT = {"gc.auto": "0", "maintenance.auto": "false", "gc.autoDetach": "false",
             "core.commitGraph": "false", "gc.writeCommitGraph": "false",
             "fetch.writeCommitGraph": "false", "pack.writeReverseIndex": "false",
             "core.multiPackIndex": "false"}


def _config_from(env: dict) -> dict:
    return {env[f"GIT_CONFIG_KEY_{i}"]: env[f"GIT_CONFIG_VALUE_{i}"]
            for i in range(int(env["GIT_CONFIG_COUNT"]))}


def test_the_childs_git_is_told_not_to_gc_repack_or_write_auxiliary_files(lane):
    assert dict(client.GIT_QUIET_CONFIG) == QUIET_GIT
    lane.behave(final="ADOPT_RESULT: stopped attempts=0: nothing")
    lane.run()
    report = lane.report()
    assert _config_from(report["env"]) == QUIET_GIT
    overrides = [report["argv"][i + 1] for i, arg in enumerate(report["argv"]) if arg == "-c"]
    policy = {o.split("=", 1)[0].rsplit(".", 1)[1]: json.loads(o.split("=", 1)[1])
              for o in overrides if o.startswith("shell_environment_policy.set.GIT_CONFIG_")}
    assert _config_from(policy) == QUIET_GIT
    include = json.loads(next(o for o in overrides if o.startswith(
        "shell_environment_policy.include_only=")).split("=", 1)[1])
    assert set(policy) <= set(include)


def test_the_shim_imposes_exactly_that_configuration_whatever_the_environment_says(lane, tmp_path):
    shim_dir = tmp_path / "shims"
    shim_dir.mkdir()
    client.write_shims(str(shim_dir), client.find_git(lane.environ()))
    bare = ["/usr/bin/env", "-i", f"PATH={shim_dir}:/usr/bin:/bin", f"HOME={lane.home}",
            "GIT_CONFIG_GLOBAL=/dev/null"]
    hostile = ["GIT_CONFIG_COUNT=2", "GIT_CONFIG_KEY_0=gc.auto", "GIT_CONFIG_VALUE_0=1",
               "GIT_CONFIG_KEY_1=alias.p", "GIT_CONFIG_VALUE_1=push"]
    for extra in ([], hostile):
        for key, value in QUIET_GIT.items():
            got = subprocess.run([*bare, *extra, "git", "config", "--get", key], cwd=lane.dir,
                                 capture_output=True, text=True)
            assert got.stdout.strip() == value, (key, extra)
        alias = subprocess.run([*bare, *extra, "git", "config", "--get", "alias.p"], cwd=lane.dir,
                               capture_output=True, text=True)
        assert alias.returncode != 0


def test_partial_objects_left_in_the_store_are_removed(lane):
    lane.behave(commit=True, stray_objects=True, final="ADOPT_RESULT: fixed attempts=1: fixed it")
    code, result, _ = lane.run()
    assert (code, result["status"]) == (0, "fixed")
    store = lane.run_dir / "objects"
    names = [path.name for path in store.rglob("*") if path.is_file()]
    assert names and not [name for name in names if name.startswith("tmp_")]
    end = result["end_head"]
    assert (store / end[:2] / end[2:]).is_file()


def test_the_confinement_probe_runs_with_the_childs_scrubbed_environment(lane, monkeypatch):
    monkeypatch.setenv("GH_TOKEN", "from-the-process")
    monkeypatch.setenv("AGENT_ORCHESTRATOR_BEARER_TOKEN", "from-the-process")
    lane.behave(final="ADOPT_RESULT: stopped attempts=0: nothing")
    lane.run()
    probe = json.loads((lane.bin / "probe-env.json").read_text())
    assert probe == lane.report()["env"]
    assert not any(client.env_denied(name) for name in probe)
    assert "from-the-process" not in probe.values() and "ADOPT_RESULT_FILE" not in probe


# ---------- the environment ----------

def test_scrub_removes_credentials_and_github_paths():
    env = {
        "PATH": "/bin", "HOME": "/h", "LANG": "C", "TMPDIR": "/t", "CODEX_HOME": "/c",
        "AGENT_ORCHESTRATOR_BEARER_TOKEN": "x", "GH_TOKEN": "x", "GH_HOST": "x", "GH_CONFIG_DIR": "x",
        "GITHUB_TOKEN": "x", "GITHUB_APP_ID": "x", "GITHUB_APP_PRIVATE_KEY": "x",
        "UNITARES_GITHUB_APP_INSTALLATION_ID": "x", "UNITARES_HTTP_API_TOKEN": "x",
        "ANTHROPIC_API_KEY": "x", "OPENAI_API_KEY": "x", "GEMINI_API_KEY": "x",
        "GOOGLE_APPLICATION_CREDENTIALS": "x", "SSH_AUTH_SOCK": "x", "GIT_ASKPASS": "x",
        "GIT_SSH_COMMAND": "x", "LEASE_PLANE_BEARER_TOKEN": "x", "SOME_SERVICE_SECRET": "x",
        "db_password": "x", "gh_token": "x",
        "XDG_RUNTIME_DIR": "/run/user/501",
    }
    assert client.scrub(env) == {"PATH": "/bin", "HOME": "/h", "LANG": "C", "TMPDIR": "/t",
                                 "CODEX_HOME": "/c"}


@BACKENDS
def test_the_child_sees_no_credential_and_gits_own_configuration_only(lane, backend):
    lane.behave(final="ADOPT_RESULT: stopped attempts=0: nothing")
    lane.run(backend, CODEX_HOME=str(lane.home / ".codex"), XDG_RUNTIME_DIR="/run/user/501")
    env = lane.report()["env"]
    assert "XDG_RUNTIME_DIR" not in env
    assert not any(client.env_denied(name) for name in env)
    for name in ("AGENT_ORCHESTRATOR_BEARER_TOKEN", "GH_TOKEN", "GITHUB_TOKEN", "OPENAI_API_KEY",
                 "GEMINI_API_KEY", "SSH_AUTH_SOCK", "UNITARES_GITHUB_APP_PRIVATE_KEY_PATH",
                 "UNITARES_CLIENT_SESSION_ID", "ADOPT_RESULT_FILE", "ADOPT_STATE_DIR"):
        assert name not in env
    assert "bearer" not in env.values()
    assert env["GIT_CONFIG_GLOBAL"] == os.devnull and env["GIT_CONFIG_NOSYSTEM"] == "1"
    assert env["GIT_TERMINAL_PROMPT"] == "0"
    assert env["GIT_AUTHOR_NAME"] == env["GIT_COMMITTER_NAME"] == "Operator Name"
    assert env["GIT_AUTHOR_EMAIL"] == "operator@example.invalid"
    # The shims and the private directory sit in the run directory, never
    # under a temporary directory, and are gone afterwards.
    first = env["PATH"].split(os.pathsep)[0]
    assert first == str(lane.run_dir / "bin") and env["TMPDIR"] == str(lane.run_dir / "work" / "tmp")
    assert not os.path.exists(first) and not (lane.run_dir / "work").exists()
    assert "CODEX_HOME" in env and "ADOPT_LANE_REAL_GIT" not in env


# ---------- the shims ----------

@BACKENDS
def test_the_shims_refuse_publishing_and_pass_other_git_through(lane, backend):
    _sh("git", "config", "alias.shove", "push", cwd=lane.dir)
    lane.behave(shims=True, commit=True, final="ADOPT_RESULT: fixed attempts=1: fixed it")
    code, result, _ = lane.run(backend)
    shims = lane.report()["shims"]
    for refused in ("push", "push origin adopt/12", "-C . push", "-c alias.p=push p",
                    "--config-env alias.p=X p", "send-pack x", "http-push x", "shove",
                    "-calias.p=push p", "-cAlias.p=push p", "--config-env=alias.p=X p",
                    "-c core.pager=cat push", "--no-pager -C . --git-dir=.git push",
                    "elsewhere -C shove", "elsewhere --git-dir shove",
                    "gh", "unitares-github"):
        assert shims[refused][0] == 3, refused
        assert "not available to the adopter" in shims[refused][1], refused
    assert shims["status --short"] == [0, ""]
    assert shims["elsewhere -C status"] == [0, ""]
    assert shims["remote -v"][0] == 0
    # The operator's global configuration is out of reach of the child's git.
    assert shims["config --get user.name"][0] != 0
    assert lane.report()["commit"][2] == [0, "Operator Name <operator@example.invalid>"]
    assert (code, result["status"]) == (0, "fixed")


def test_the_shim_holds_the_real_git_path_and_needs_nothing_from_the_environment(lane, tmp_path):
    shim_dir = tmp_path / "shims"
    shim_dir.mkdir()
    real = client.find_git(lane.environ())
    client.write_shims(str(shim_dir), real)
    text = (shim_dir / "git").read_text()
    assert repr(real) in text and "ADOPT_LANE_REAL_GIT" not in text
    bare = ["/usr/bin/env", "-i", f"PATH={shim_dir}:/usr/bin:/bin"]
    status = subprocess.run([*bare, "git", "status", "--short"], cwd=lane.dir,
                            capture_output=True, text=True)
    assert (status.returncode, status.stdout) == (0, ""), status.stderr
    # Naming another program as the real git changes nothing.
    for extra in ([], ["ADOPT_LANE_REAL_GIT=/usr/bin/true"]):
        push = subprocess.run([*bare, *extra, "git", "push"], cwd=lane.dir, capture_output=True,
                              text=True)
        assert push.returncode == 3 and "not available to the adopter" in push.stderr
    version = subprocess.run([*bare, "ADOPT_LANE_REAL_GIT=/usr/bin/true", "git", "--version"],
                             cwd=lane.dir, capture_output=True, text=True)
    assert version.stdout.startswith("git version")


# ---------- the run's own object store ----------

@BACKENDS
def test_new_objects_land_in_the_runs_store_and_the_repositorys_is_untouched(lane, backend):
    common = lane.main / ".git" / "objects"
    before = sorted(str(path.relative_to(common)) for path in common.rglob("*"))
    lane.behave(commit=True, final="ADOPT_RESULT: fixed attempts=1: fixed it")
    code, result, _ = lane.run(backend)
    assert (code, result["status"]) == (0, "fixed")
    store = lane.run_dir / "objects"
    assert result["objects_dir"] == str(store) and store.is_dir()  # it survives the cleanup
    env = lane.report()["env"]
    assert env["GIT_OBJECT_DIRECTORY"] == str(store)
    assert env["GIT_ALTERNATE_OBJECT_DIRECTORIES"] == str(common)
    assert sorted(str(path.relative_to(common)) for path in common.rglob("*")) == before
    end = result["end_head"]
    assert (store / end[:2] / end[2:]).is_file()
    # The broker reads the commit the same way: the run's store, then the
    # repository's through the alternates variable.
    look = [client.find_git(lane.environ()), "--git-dir", str(lane.main / ".git"), "cat-file",
            "-t", end]
    plain = {"PATH": os.environ["PATH"], "GIT_CONFIG_GLOBAL": os.devnull}
    assert subprocess.run(look, env=plain, capture_output=True).returncode != 0
    both = subprocess.run(look, capture_output=True, text=True, env={
        **plain, "GIT_OBJECT_DIRECTORY": str(store),
        "GIT_ALTERNATE_OBJECT_DIRECTORIES": str(common)})
    assert both.stdout.strip() == "commit"


def test_the_objects_dir_is_named_even_when_the_run_fails_and_never_before_it_exists(lane):
    lane.behave(exit=3, stderr="boom")
    _, result, _ = lane.run()
    assert result["status"] == "error" and result["objects_dir"] == str(lane.run_dir / "objects")
    (lane.run_dir / "objects").rmdir()
    _, result, _ = lane.run(ADOPT_BLOCKER="tidy")
    assert result["objects_dir"] == "" and not (lane.run_dir / "objects").exists()


def test_a_request_file_may_not_be_the_runs_objects_path(lane):
    store = lane.run_dir / "objects"
    code, result, err = lane.run(ADOPT_RESULT_FILE=str(store))
    assert code == client.EXIT_BAD_INPUT and result is None and "ADOPT_RESULT_FILE" in err
    assert not store.exists() and not (lane.bin / "report.json").exists()
    store.write_text("{}")
    code, result, _ = lane.run(ADOPT_FACTS_FILE=str(store))
    assert code == client.EXIT_BAD_INPUT and "ADOPT_FACTS_FILE" in result["reason"]
    assert result["objects_dir"] == "" and not (lane.bin / "report.json").exists()
    for name in ("ADOPT_FACTS_FILE", "ADOPT_RESULT_FILE"):
        with pytest.raises(client.Refusal, match="objects"):
            client.run_file(lane.environ(**{name: str(store)}), name)


def test_writing_the_result_onto_a_directory_does_not_raise(lane):
    blocked = lane.run_dir / "taken"
    blocked.mkdir()
    assert client.write_result(str(blocked), {"status": "error"}) is False
    assert blocked.is_dir() and sorted(path.name for path in lane.run_dir.iterdir()) == [
        "facts.json", "taken"]
    assert client.write_result(str(lane.result), {"status": "error"}) is True


def test_an_empty_objects_dir_the_dispatcher_made_is_accepted(lane):
    store = lane.run_dir / "objects"
    store.mkdir(mode=0o700)
    lane.behave(commit=True, final="ADOPT_RESULT: fixed attempts=1: fixed it")
    code, result, _ = lane.run()
    assert (code, result["status"], result["objects_dir"]) == (0, "fixed", str(store))
    assert any(path.is_file() for path in store.rglob("*"))


def test_an_objects_dir_with_anything_in_it_is_refused(lane):
    store = lane.run_dir / "objects"
    (store / "pack").mkdir(parents=True)
    code, result, _ = lane.run()
    assert code == client.EXIT_BAD_INPUT and "not empty" in result["reason"]
    assert result["objects_dir"] == "" and not (lane.bin / "report.json").exists()


def test_an_objects_dir_owned_by_someone_else_is_refused(lane, monkeypatch):
    (lane.run_dir / "objects").mkdir()
    other = os.getuid() + 1
    monkeypatch.setattr(client.os, "getuid", lambda: other)
    with pytest.raises(client.Refusal, match="owned by another user"):
        client.run_objects_dir(str(lane.result))


def test_an_objects_dir_that_is_a_link_is_refused(lane):
    (lane.run_dir / "objects").symlink_to(lane.main / ".git" / "objects")
    code, result, _ = lane.run()
    assert code == client.EXIT_BAD_INPUT and "objects" in result["reason"]
    assert result["objects_dir"] == "" and not (lane.bin / "report.json").exists()


# ---------- the result file ----------

@BACKENDS
def test_a_committed_fix_is_reported_fixed(lane, backend):
    lane.behave(commit=True, final="I merged the base.\n\nADOPT_RESULT: fixed attempts=1: "
                                   "merged origin/master and fixed the import")
    code, result, _ = lane.run(backend)
    assert code == 0
    assert result == {
        "schema": "cirwel.pr_adopt_result.v1", "status": "fixed",
        "reason": "merged origin/master and fixed the import", "attempts": 1,
        "model": client.CODEX_DEFAULT_MODEL,
        "family": "openai",
        "start_head": lane.start, "end_head": lane.head(),
        "objects_dir": str(lane.run_dir / "objects"),
    }
    assert result["end_head"] != lane.start
    assert sorted(path.name for path in lane.run_dir.iterdir()) == ["facts.json", "objects",
                                                                    "result.json"]
    assert lane.result.stat().st_mode & 0o777 == 0o600


@BACKENDS
@pytest.mark.parametrize("final", [None, "", "All done, the branch is fixed.",
                                   "ADOPT_RESULT: merged", "ADOPT_RESULT: error: no",
                                   "ADOPT_RESULT: rate_limited", "the result is ADOPT_RESULT: fixed"])
def test_a_missing_result_line_is_an_error(lane, backend, final):
    lane.behave(commit=True, final=final)
    code, result, _ = lane.run(backend)
    assert code == client.EXIT_ERROR
    assert result["status"] == "error" and "no ADOPT_RESULT line" in result["reason"]
    assert result["end_head"] == lane.head() != result["start_head"]


def test_fixed_with_an_unchanged_head_is_downgraded_to_error(lane):
    lane.behave(final="ADOPT_RESULT: fixed attempts=1: all good")
    code, result, _ = lane.run()
    assert code == client.EXIT_ERROR and result["status"] == "error"
    assert "head did not move" in result["reason"] and result["attempts"] == 1
    assert result["start_head"] == result["end_head"] == lane.start


def test_uncommitted_changes_are_not_checked_after_the_run(lane):
    # Checking would mean running git status in a worktree the run could
    # reconfigure. Only commits can be pushed, so the commit is what counts.
    lane.behave(commit=True, dirty=True, final="ADOPT_RESULT: fixed attempts=1: all good")
    _, result, _ = lane.run()
    assert result["status"] == "fixed" and result["end_head"] == lane.head() != lane.start


def test_leaving_the_branch_changes_a_pointer_and_is_an_error(lane):
    lane.behave(commit=True, detach=True, final="ADOPT_RESULT: fixed attempts=1: all good")
    code, result, err = lane.run()
    assert code == client.EXIT_ERROR
    assert (result["status"], result["reason"]) == ("error", "repository pointers changed")
    assert "repository pointers changed" in err


@BACKENDS
@pytest.mark.parametrize("how", ["dotgit", "commondir"])
def test_a_forged_repository_is_an_error_and_none_of_its_programs_run(lane, backend, how):
    # The stand-in is not sandboxed, so it can do what the sandboxes forbid:
    # point the worktree at a repository of its own, with a clean filter that
    # would run a program if any git command touched the worktree afterwards.
    lane.behave(commit=True, forge=how, final="ADOPT_RESULT: fixed attempts=1: all good")
    code, result, _ = lane.run(backend)
    assert code == client.EXIT_ERROR
    assert (result["status"], result["reason"]) == ("error", "repository pointers changed")
    assert not (lane.bin / "filter-ran").exists()
    # The head is the real repository's, read by its recorded git directory.
    real = _sh("git", "--git-dir", str(lane.main / ".git"), "rev-parse", "refs/heads/adopt/12",
               cwd=lane.tmp)
    forged = (lane.dir / "fake" / ".git" / "refs" / "heads" / "adopt" / "12").read_text().strip()
    assert result["end_head"] == real != forged
    assert result["start_head"] == lane.start != real
    # The hazard is real: the status this client no longer runs after the
    # model would have started the forgery's program, outside any sandbox.
    subprocess.run(
        [client.find_git(lane.environ()), "-C", str(lane.dir), "status", "--porcelain"],
        capture_output=True, env={
            "PATH": os.environ["PATH"], "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_OBJECT_DIRECTORY": result["objects_dir"],
            "GIT_ALTERNATE_OBJECT_DIRECTORIES": str(lane.main / ".git" / "objects")})
    assert (lane.bin / "filter-ran").exists()


def test_no_git_command_runs_in_the_worktree_after_the_model(lane, monkeypatch):
    lane.behave(commit=True, final="ADOPT_RESULT: fixed attempts=1: all good")
    real_run_cli, real_git, after = client.run_cli, client._git, []

    def run_cli(*args, **kwargs):
        ran = real_run_cli(*args, **kwargs)
        monkeypatch.setattr(client, "_git", lambda *a, **k: after.append(a) or real_git(*a, **k))
        return ran

    monkeypatch.setattr(client, "run_cli", run_cli)
    _, result, _ = lane.run()
    assert result["status"] == "fixed" and after == []


def test_a_packed_branch_gets_its_ref_and_reflog_directories_before_the_run(lane):
    git_dir = lane.main / ".git"
    _sh("git", "pack-refs", "--all", cwd=lane.main)
    for part in ("refs/heads/adopt", "logs/refs/heads/adopt"):
        if (git_dir / part).is_dir():
            for leftover in (git_dir / part).iterdir():
                leftover.unlink()
            (git_dir / part).rmdir()
    assert not (git_dir / "refs" / "heads" / "adopt").exists()
    lane.behave(commit=True, final="ADOPT_RESULT: fixed attempts=1: all good")
    code, result, _ = lane.run()
    assert (code, result["status"]) == (0, "fixed")
    assert result["start_head"] == lane.start and result["end_head"] == lane.head() != lane.start
    table = next(arg for arg in lane.report()["argv"] if ".filesystem=" in arg)
    for part in ("refs/heads/adopt", "logs/refs/heads/adopt"):
        assert (git_dir / part).is_dir()
        assert f'"{git_dir / part}"="write"' not in table
        assert f'"{git_dir / part}/12"="write"' in table
    assert f'"{git_dir}/refs/heads/adopt/12.lock"="write"' in table


@BACKENDS
def test_cleanup_of_a_read_only_tree_does_not_discard_the_result(lane, backend):
    lane.behave(commit=True, readonly_tmp=True,
                final="ADOPT_RESULT: fixed attempts=1: merged the base")
    code, result, err = lane.run(backend)
    assert (code, result["status"]) == (0, "fixed"), err
    assert result["end_head"] == lane.head() != lane.start
    assert sorted(path.name for path in lane.run_dir.iterdir()) == ["facts.json", "objects",
                                                                    "result.json"]


@BACKENDS
def test_an_exception_after_a_commit_still_records_where_the_branch_is(lane, backend,
                                                                      monkeypatch):
    def boom(**kwargs):
        raise RuntimeError("after the run")

    monkeypatch.setattr(client, "classify", boom)
    lane.behave(commit=True, final="ADOPT_RESULT: fixed attempts=1: all good")
    code, result, _ = lane.run(backend)
    assert code == client.EXIT_ERROR
    assert result["status"] == "error" and result["reason"] == "client exception: RuntimeError"
    assert result["start_head"] == lane.start and result["end_head"] == lane.head() != lane.start
    assert not (lane.run_dir / "work").exists() and not (lane.run_dir / "bin").exists()


@BACKENDS
@pytest.mark.parametrize("said", ["stopped", "no_change_needed", "fixed"])
def test_a_missing_branch_is_an_error_whatever_the_model_reported(lane, backend, said):
    lane.behave(delete_branch=True, final=f"ADOPT_RESULT: {said} attempts=0: all in order")
    code, result, _ = lane.run(backend)
    assert code == client.EXIT_ERROR
    assert (result["status"], result["reason"]) == ("error", "adopt branch missing")
    assert result["end_head"] == "" and result["start_head"] == lane.start


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    # A killed child of an exited parent is reaped by init; one of ours shows
    # as a zombie until then.
    state = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True)
    return bool(state.stdout.strip()) and not state.stdout.strip().startswith("Z")


@BACKENDS
def test_processes_the_run_left_behind_are_killed_before_the_head_is_read(lane, backend):
    lane.behave(commit=True, orphans=True, final="ADOPT_RESULT: fixed attempts=1: all good")
    code, result, _ = lane.run(backend)
    assert (code, result["status"]) == (0, "fixed")
    deadline = time.monotonic() + 10
    pids = lane.report()["orphans"]
    while any(_alive(pid) for pid in pids) and time.monotonic() < deadline:
        time.sleep(0.1)
    assert [pid for pid in pids if _alive(pid)] == []


def test_the_sweep_spares_a_process_that_was_in_the_worktree_before_the_run(lane):
    # An editor the operator opened there a moment ago is not the run's,
    # however young it is: only what appeared during the run can be.
    older = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"],
                             cwd=lane.dir, start_new_session=True)
    try:
        lane.behave(commit=True, orphans=True, final="ADOPT_RESULT: fixed attempts=1: all good")
        _, result, _ = lane.run()
        assert result["status"] == "fixed" and older.poll() is None
    finally:
        older.kill()
        older.wait()


def test_only_processes_that_appeared_during_the_run_qualify(monkeypatch):
    table = [
        {"pid": 11, "age": 2.0, "text": "vim notes", "exe": "/usr/bin/vim", "cwd": "/wt/r-adopt-1"},
        {"pid": 12, "age": 2.0, "text": "sleep 9", "exe": "/bin/sleep", "cwd": "/wt/r-adopt-1"},
        {"pid": 13, "age": 2.0, "text": "sleep 9", "exe": "/bin/sleep", "cwd": "/elsewhere"},
        {"pid": 14, "age": 2.0, "text": "x /priv/root/bin/tool", "exe": "x", "cwd": "/"},
        {"pid": 15, "age": 2.0, "text": "/wt/r-adopt-1/bin/server", "exe": "/wt/r-adopt-1/bin/server",
         "cwd": "/"},
    ]
    monkeypatch.setattr(client, "_processes", lambda: table)
    monkeypatch.setattr(client.os, "getsid", lambda pid: 99)
    found = client.survivors(1, "/priv/root", "/wt/r-adopt-1", before={11, 14})
    assert found == [12, 15]
    # Without a snapshot nothing is judged by where it runs.
    assert client.survivors(1, "/priv/root", "/wt/r-adopt-1", before=None) == [14]


def test_a_failing_sweep_changes_nothing(lane, monkeypatch):
    def boom():
        raise RuntimeError("no process table")

    monkeypatch.setattr(client, "_processes", boom)
    lane.behave(commit=True, final="ADOPT_RESULT: fixed attempts=1: all good")
    _, result, _ = lane.run()
    assert result["status"] == "fixed"


def test_stopped_and_no_change_needed_pass_through_with_their_reason(lane):
    lane.behave(final="ADOPT_RESULT: stopped attempts=2: the conflict needs a design choice")
    code, result, _ = lane.run()
    assert (code, result["status"], result["attempts"]) == (0, "stopped", 2)
    assert result["reason"] == "the conflict needs a design choice"
    lane.behave(final="`ADOPT_RESULT: no_change_needed`")
    code, result, _ = lane.run()
    assert (code, result["status"], result["attempts"]) == (0, "no_change_needed", 0)
    assert result["reason"] == "no change needed"


def test_the_last_result_line_wins_and_the_reason_is_bounded(lane):
    lane.behave(final="ADOPT_RESULT: fixed attempts=1: first\nmore\n"
                      "ADOPT_RESULT: stopped attempts=7: " + "why\t" * 200)
    _, result, _ = lane.run()
    assert result["status"] == "stopped" and result["attempts"] == 2
    assert len(result["reason"]) == client.REASON_MAX and "\t" not in result["reason"]


def test_a_result_line_in_the_stream_but_not_the_final_message_does_not_count(lane):
    lane.behave(commit=True, stderr="ADOPT_RESULT: fixed attempts=1: from a log", final="done")
    _, result, _ = lane.run()
    assert result["status"] == "error"


@BACKENDS
def test_the_deadline_stops_the_cli_and_still_writes_the_result(lane, backend):
    lane.behave(commit=True, sleep=60, final="ADOPT_RESULT: fixed attempts=1: late")
    began = time.monotonic()
    code, result, _ = lane.run(backend, ADOPT_DEADLINE_S="1.5")
    assert time.monotonic() - began < 30
    assert code == client.EXIT_DEADLINE
    assert result["status"] == "error" and "deadline" in result["reason"]
    assert result["start_head"] == lane.start and result["end_head"] == lane.head() != lane.start


@pytest.mark.parametrize("message", [
    "ERROR: You've hit your usage limit. Try again at 9:10 PM.",
    "429 Too Many Requests", "RESOURCE_EXHAUSTED: quota exceeded for model",
])
def test_an_early_death_with_a_quota_message_is_rate_limited(lane, message):
    lane.behave(exit=1, stderr=message)
    code, result, _ = lane.run()
    assert code == client.EXIT_RATE_LIMITED
    assert result["status"] == "rate_limited" and "usage limit" in result["reason"]
    assert result["start_head"] == result["end_head"] == lane.start


def test_an_early_death_without_a_quota_message_is_an_error(lane):
    lane.behave(exit=3, stderr="panic: something else broke")
    code, result, _ = lane.run()
    assert code == client.EXIT_ERROR and result["status"] == "error"
    assert "exited 3" in result["reason"] and "something else broke" in result["reason"]


def test_a_late_death_with_a_quota_message_is_an_error_not_rate_limited(lane, monkeypatch):
    monkeypatch.setattr(client, "RATE_LIMIT_WINDOW_S", 0.0)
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
    assert result["start_head"] == result["end_head"] == lane.start
    assert result["model"] == client.CODEX_DEFAULT_MODEL and "RuntimeError" in err


def test_a_cli_that_cannot_start_writes_an_error_result(lane):
    cli = lane.bin / "broken"
    cli.write_text("#!/nonexistent/interpreter\n")
    cli.chmod(0o700)
    code, result, _ = lane.run(ADOPT_CLI=str(cli))
    assert result["status"] == "error" and code != 0


@needs_no_admin_codex_config
@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGINT])
def test_a_signal_after_a_commit_records_the_moved_head(process_lane, sig):
    lane = process_lane
    # The stand-in commits, then is still running when the signal arrives.
    lane.behave(commit=True, sleep=60, final="ADOPT_RESULT: fixed attempts=1: late")
    proc = subprocess.Popen([sys.executable, "-I", str(CLIENT)], env=lane.environ(),
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    deadline = time.monotonic() + 30
    while not (lane.bin / "report.json").exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert (lane.bin / "report.json").exists()
    proc.send_signal(sig)
    assert proc.wait(timeout=40) == 128 + sig
    result = json.loads(lane.result.read_text())
    assert result["status"] == "error"
    assert result["reason"] == ("the client was terminated" if sig == signal.SIGTERM
                                else "the client was interrupted")
    assert result["start_head"] == lane.start
    assert result["end_head"] == lane.head() != lane.start
    assert not (lane.run_dir / "work").exists() and not (lane.run_dir / "bin").exists()


@needs_no_admin_codex_config
def test_sigterm_stops_the_cli_and_writes_the_result(process_lane):
    lane = process_lane
    lane.behave(sleep=60, final="ADOPT_RESULT: fixed attempts=1: late")
    proc = subprocess.Popen([sys.executable, "-I", str(CLIENT)], env=lane.environ(),
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    deadline = time.monotonic() + 30
    while not (lane.bin / "report.json").exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert (lane.bin / "report.json").exists()
    proc.send_signal(signal.SIGTERM)
    assert proc.wait(timeout=40) == 128 + signal.SIGTERM
    result = json.loads(lane.result.read_text())
    assert result["status"] == "error" and result["reason"] == "the client was terminated"
    assert result["start_head"] == lane.start


@needs_no_admin_codex_config
def test_the_client_runs_isolated_as_the_profile_starts_it(process_lane):
    lane = process_lane
    lane.behave(commit=True, final="ADOPT_RESULT: fixed attempts=0: merged the base")
    proc = subprocess.run([sys.executable, "-I", str(CLIENT)], env=lane.environ(),
                          capture_output=True, text=True, timeout=120)
    assert proc.returncode == 0, proc.stderr
    assert json.loads(lane.result.read_text())["status"] == "fixed"


def test_an_earlier_result_is_replaced_whole(lane):
    lane.result.write_text('{"status": "fixed", "stale": true}')
    lane.behave(final="ADOPT_RESULT: stopped attempts=0: nothing")
    _, result, _ = lane.run()
    assert result["status"] == "stopped" and "stale" not in result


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
    assert client.parse_result_line(example) == (
        "fixed", 1, "merged the base and updated one import the merge broke")
    assert "log_tail" in text and "never rebase" in text.lower()
    # It claims no authority of its own, and has the model check the facts file.
    assert '"schema": "cirwel.pr_adopt_facts.v1"' in text
    assert "standing permission" not in text


def test_a_brief_others_can_write_is_refused(lane):
    lane.brief.chmod(0o666)
    _, result, _ = lane.run()
    assert result["status"] == "error" and "writable by group or others" in result["reason"]
