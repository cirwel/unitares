"""consult(project_dir=...): which directory a host may read, and who may ask."""
import json
import os
import shutil
import subprocess
from unittest.mock import patch

import pytest

from src import inference_config
from src.audit_log import audit_logger
from src.mcp_handlers.context import SessionSignals
from src.mcp_handlers.support import claude_cli_client, codex_app_server_client, consultation
from src.mcp_handlers.support import host_adapter
from src.mcp_handlers.support.inference_outcome import InferenceFailure, InferenceOutcome
from src.mcp_handlers.support.project_access import ProjectRefusal, resolve_project_dir
from src.trusted_networks import from_this_machine

CLAUDE, CODEX, AGY = "claude:host-adapter", "codex:host-adapter", "antigravity:host-adapter"
CALLER = "11111111-1111-4111-8111-111111111111"


def _git(cwd, *args):
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
                   cwd=cwd, check=True, capture_output=True)


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "home" / "app"
    (root / "sub").mkdir(parents=True)
    _git(root, "init", "-q")
    (root / "a.txt").write_text("a")
    _git(root, "add", "a.txt")
    _git(root, "commit", "-qm", "a")
    _git(root, "worktree", "add", "-q", "-b", "topic", str(tmp_path / "home" / "app-topic"))
    return root


def _reason(raw, projects):
    with pytest.raises(ProjectRefusal) as caught:
        resolve_project_dir(str(raw), [str(p) for p in projects])
    assert str(raw) not in str(caught.value)
    return caught.value.reason


def test_listed_project_and_its_working_copies_are_accepted(repo):
    real = os.path.realpath(repo)
    assert resolve_project_dir(str(repo), [str(repo)]) == (real, real)
    copy = repo.parent / "app-topic"
    assert resolve_project_dir(str(copy), [str(repo)]) == (os.path.realpath(copy), real)
    link = repo.parent / "link"
    link.symlink_to(repo)
    assert resolve_project_dir(str(link), [str(repo)]) == (real, real)


def test_everything_else_is_refused(repo, tmp_path):
    other = tmp_path / "home" / "other"
    other.mkdir()
    # A .git file that merely points at the project does not make it a copy.
    (other / ".git").write_text(f"gitdir: {repo}/.git\n")
    for path in (other, repo.parent, repo / "sub", tmp_path):
        assert _reason(path, [repo]) == "project_not_listed"
    assert _reason(repo / ".git", [repo]) == "project_dir_protected"
    assert _reason(repo, []) == "project_reading_off"
    assert _reason("app", [repo]) == "project_dir_not_absolute"
    assert _reason(repo.parent / "gone", [repo]) == "project_dir_missing"
    odd = tmp_path / "a[b]"
    odd.mkdir()
    assert _reason(odd, [repo]) == "project_dir_unsafe_name"


def test_a_removed_working_copy_opens_nothing(repo):
    """Git keeps listing a removed copy; what stands there now is not one."""
    copy, outside = repo.parent / "app-topic", repo.parent / "outside"
    outside.mkdir()
    shutil.rmtree(copy)
    copy.symlink_to(outside)
    for path in (copy, outside):
        assert _reason(path, [repo]) == "project_not_listed"
    copy.unlink()
    copy.mkdir()
    assert _reason(copy, [repo]) == "project_not_listed"
    # Only one side pointing at the other is not enough.
    entry = repo / ".git" / "worktrees" / "app-topic"
    (outside / ".git").write_text(f"gitdir: {entry}\n")
    assert _reason(outside, [repo]) == "project_not_listed"


def test_home_and_a_project_without_its_own_git_are_refused(repo, monkeypatch):
    monkeypatch.setenv("HOME", str(repo.parent / "app-topic" / "me"))
    assert _reason(repo.parent / "app-topic", [repo]) == "project_not_listed"
    child = repo / "child"
    child.mkdir()
    assert _reason(child, [child]) == "project_not_listed"
    assert _reason(repo.parent / "app-topic", [child]) == "project_not_listed"


@pytest.mark.parametrize("where", ["", "child", "deep/er/child"])
def test_git_data_under_another_name_is_refused(repo, where):
    inner = repo / where
    inner.mkdir(parents=True, exist_ok=True)
    assert resolve_project_dir(str(repo), [str(repo)])
    _git(repo.parent, "init", "-q", f"--separate-git-dir={inner}/.store", str(inner))
    assert _reason(repo, [repo]) == "project_dir_protected"


def test_a_bare_repository_inside_is_refused_and_an_ordinary_nested_one_is_not(repo):
    _git(repo, "init", "-q", "vendor")
    assert resolve_project_dir(str(repo), [str(repo)])
    _git(repo, "init", "-q", "--bare", "mirror")
    assert _reason(repo, [repo]) == "project_dir_protected"


@pytest.mark.parametrize("pointer", ["", "gitdir:", "gitdir:  \n", "gitdir: ." + "/" * 5000])
def test_a_directory_with_an_unusable_git_pointer_is_not_a_checkout(tmp_path, pointer):
    root = tmp_path / "plain"
    root.mkdir()
    (root / ".git").write_text(pointer)
    assert _reason(root, [root]) == "project_not_listed"


def test_listing_one_working_copy_does_not_open_the_others(repo):
    copy = repo.parent / "app-topic"
    _git(repo, "worktree", "add", "-q", "-b", "other", str(repo.parent / "app-other"))
    assert resolve_project_dir(str(copy), [str(copy)])[0] == os.path.realpath(copy)
    for path in (repo, repo.parent / "app-other"):
        assert _reason(path, [copy]) == "project_not_listed"


def test_a_listed_directory_that_is_not_a_checkout_only_disables_itself(repo):
    gone = str(repo.parent / "gone")
    config = _parse([gone, str(repo.parent), str(repo)])
    assert resolve_project_dir(str(repo), config.projects)[1] == os.path.realpath(repo)
    assert _reason(repo.parent, config.projects) == "project_not_listed"
    assert "cannot be read" in "\n".join(inference_config.describe(
        inference_config.LoadResult("loaded", config)))


def _parse(projects):
    return inference_config.parse_text(json.dumps({"version": 1, "projects": projects}))


def test_hosts_file_lists_single_projects_only(repo):
    assert inference_config.default_config().projects == ()
    assert _parse([str(repo), str(repo)]).projects == (os.path.realpath(repo),)
    for bad in (["app"], ["/"], [os.path.expanduser("~")],
                [f"{repo}:/etc"], [7], "x"):
        with pytest.raises(inference_config.InferenceConfigError):
            _parse(bad)
    # The colon may only appear once a link is resolved.
    odd, link = repo.parent / "a:b", repo.parent / "plain"
    shutil.copytree(repo, odd)
    link.symlink_to(odd)
    with pytest.raises(inference_config.InferenceConfigError):
        _parse([str(link)])


def _scope(peer="127.0.0.1", headers=(), **extra):
    return {"client": (peer, 1), "headers": [(k.encode(), v.encode()) for k, v in headers], **extra}


@pytest.mark.parametrize("scope,expected", [
    (_scope(), True), (_scope("::1"), True), (_scope("::ffff:127.0.0.1"), True),
    ({"client": None, "headers": [], "unitares_peer_pid": 7}, True),
    (_scope("192.168.1.9"), False), (_scope("8.8.8.8"), False),
    (_scope(unitares_public_listener=True), False),
    (_scope(headers=[("X-Forwarded-For", "8.8.8.8")]), False),
    (_scope(headers=[("cf-connecting-ip", "8.8.8.8")]), False),
    ({}, False), ({"client": ("unknown", 0)}, False),
])
def test_only_local_requests_count_as_this_machine(scope, expected):
    assert from_this_machine(scope) is expected


@pytest.mark.parametrize("oauth,expected", [(None, True), ("oauth:x", False)])
def test_mcp_transport_records_it(oauth, expected):
    from src.mcp_handlers.context import get_session_signals
    from src.services import mcp_transport_service as transport

    tokens = transport.capture_transport_context(_scope(), oauth_client_id=oauth)
    try:
        assert get_session_signals().same_machine is expected
    finally:
        transport.reset_transport_context(tokens)


@pytest.fixture
def ask(repo, monkeypatch):
    sent = []
    answer = [InferenceOutcome.failed("no", code="DELEGATED_INFERENCE_FAILED", category="system_error",
                                      details={"dispatch_phase": "terminal", "exit_status": 1},
                                      execution_started=True)]
    records = []

    async def delegate(request):
        sent.append(request)
        return answer[0]

    config = _parse([str(repo)])
    monkeypatch.setattr(codex_app_server_client, "TEMP_ROOTS", ())
    monkeypatch.setattr(consultation, "project_reading_available", lambda: True)
    monkeypatch.setattr(inference_config, "load", lambda environ=None: inference_config.LoadResult("loaded", config))
    monkeypatch.setattr(consultation, "run_delegated_inference", delegate)
    monkeypatch.setattr(consultation, "host_adapter_available", lambda host: True)
    monkeypatch.setattr(consultation, "get_context_resolved_agent_id", lambda: CALLER)
    monkeypatch.setattr(audit_logger, "log_consultation",
                        lambda *a, **k: records.append(k["record"]))

    async def call(local=True, **arguments):
        sent.clear()
        records.clear()
        signals = SessionSignals(transport="mcp", same_machine=local)
        with patch.object(consultation, "get_session_signals", lambda: signals):
            result = await consultation.handle_consult({
                "brief": "q", "project_dir": str(repo), "privacy": "cloud_allowed", **arguments})
        return json.loads(result[0].text), list(sent), list(records)

    call.answer = answer
    return call


@pytest.mark.asyncio
async def test_a_reading_host_gets_the_directory_and_the_record_says_so(ask, repo):
    _, sent, records = await ask(host_id=CODEX)
    assert [r.project_dir for r in sent] == [os.path.realpath(repo)]
    assert "read-only tools" in sent[0].prompt
    assert records[0]["request"]["access"] == "project"
    assert records[0]["request"]["project"] == "app"
    assert records[0]["failure"]["upstream"]["reason"] == "cli_error"
    assert str(repo) not in json.dumps(records)


@pytest.mark.asyncio
async def test_without_project_dir_nothing_changes(ask):
    _, sent, records = await ask(host_id=CODEX, project_dir=None)
    assert sent[0].project_dir is None and "read-only tools" not in sent[0].prompt
    assert records[0]["request"]["access"] == "brief" and "project" not in records[0]["request"]


@pytest.mark.asyncio
@pytest.mark.parametrize("arguments", [
    {"host_id": CODEX, "local": False},
    {"host_ids": [CODEX, AGY], "local": False},
    {"host_id": CODEX, "project_dir": "/"},
    {"host_ids": [CODEX, CLAUDE], "project_dir": "/"},
    {"host_id": AGY},
    {"host_id": CODEX, "privacy": "local"},
    {"host_id": CODEX, "allow_degraded": True},
    {"effort": "standard"},
    {"host_id": "ollama:local"},
])
async def test_a_refused_call_reaches_no_host(ask, arguments):
    with patch.object(consultation, "run_model_inference") as local_model:
        reply, sent, _ = await ask(**arguments)
    assert sent == [] and not local_model.called
    # A council reports its members' refusals under its own code.
    codes = json.dumps(reply)
    assert "CONSULT_PROJECT_REFUSED" in codes or "CONSULT_POLICY_UNSATISFIED" in codes


@pytest.mark.asyncio
@pytest.mark.parametrize("host", [CLAUDE, CODEX])
async def test_a_project_under_a_shared_temporary_directory_is_refused(ask, repo, monkeypatch, host):
    monkeypatch.setattr(codex_app_server_client, "TEMP_ROOTS", (str(repo.parent),))
    reply, sent, _ = await ask(host_id=host)
    assert sent == [] and reply["error_code"] == "CONSULT_PROJECT_REFUSED"


@pytest.mark.asyncio
@pytest.mark.parametrize("arguments", [{"host_id": CODEX}, {"host_ids": [CODEX, AGY]}])
async def test_without_launch_profiles_no_host_is_contacted(ask, monkeypatch, arguments):
    monkeypatch.setattr(consultation, "project_reading_available", host_adapter.project_reading_available)
    monkeypatch.setenv("UNITARES_ORCHESTRATOR_PROFILES", "0")
    reply, sent, _ = await ask(**arguments)
    assert sent == [] and "CONSULT_PROJECT_REFUSED" in json.dumps(reply)


@pytest.mark.asyncio
@pytest.mark.parametrize("arguments", [{"host_id": CODEX}, {"effort": "thorough"}, {"host_ids": [CODEX, CLAUDE]}])
async def test_an_unidentified_caller_learns_nothing_about_the_list(ask, monkeypatch, arguments):
    looked = []
    monkeypatch.setattr(consultation, "get_context_resolved_agent_id", lambda: None)
    monkeypatch.setattr(consultation.project_access, "resolve_project_dir", lambda *a: looked.append(a))
    reply, sent, _ = await ask(**arguments)
    assert reply["error_code"] == "CONSULT_IDENTITY_REQUIRED"
    assert sent == [] and looked == [] and '"project"' not in json.dumps(reply)


@pytest.mark.asyncio
async def test_a_call_that_reached_no_host_is_not_recorded_as_a_project_read(ask, monkeypatch):
    def only_codex_refused(host_id, config):
        return ("CONSULT_POLICY_UNSATISFIED", "off", "none") if host_id == CODEX else None

    monkeypatch.setattr(consultation, "_pinned_host_refusal", only_codex_refused)
    _, sent, records = await ask(host_ids=[CODEX, CLAUDE])
    assert [r.host_id for r in sent] == [CLAUDE]
    assert sorted(r["request"]["access"] for r in records) == ["brief", "project"]
    assert sum("project" in r["request"] for r in records) == 1
    monkeypatch.setattr(consultation, "_thorough_plan",
                        lambda *a, **k: consultation.ThoroughPlan(peers=(), skipped=()))
    _, sent, records = await ask(effort="thorough")
    assert sent == [] and records[0]["request"]["access"] == "brief"
    assert "project" not in records[0]["request"]
    # Incompatible options are refused even when no host can be chosen.
    reply, sent, _ = await ask(effort="thorough", allow_degraded=True)
    assert sent == [] and reply["error_code"] == "CONSULT_POLICY_UNSATISFIED"


@pytest.mark.asyncio
async def test_a_host_that_never_started_is_not_recorded_as_reading(ask):
    ask.answer[0] = InferenceOutcome.failed(
        "no", code="INFERENCE_HOST_UNAVAILABLE", category="system_error",
        details={"dispatch_phase": "preflight"}, execution_started=False)
    _, sent, records = await ask(host_id=CODEX)
    assert len(sent) == 1 and records[0]["request"]["access"] == "brief"
    assert "project" not in records[0]["request"]


def test_recovery_text_says_what_the_host_could_read():
    assert set(consultation._PROJECT_HINT_RECOVERY) == set(consultation._HINT_RECOVERY)
    with patch.object(consultation, "_failure_hint", lambda failure: "host_needs_input"):
        plain = consultation._recovery_for_upstream(None, lane="thorough")
        reading = consultation._recovery_for_upstream(None, lane="thorough", project_dir="/p")
    assert "only the brief" in plain and "only the brief" not in reading


def test_the_next_host_starts_only_if_a_project_read_still_fits():
    for project_dir, expected in ((None, CODEX), ("/p", None)):
        request = consultation.ConsultRequest(
            brief="q", requester_uuid=None, project_dir=project_dir, thorough_peers=(CLAUDE, CODEX))
        with patch.object(consultation, "host_adapter_available", lambda host: True):
            assert consultation._find_next_peer(request, [CLAUDE], remaining_s=330)[0] == expected


@pytest.mark.asyncio
async def test_in_a_council_only_reading_hosts_get_the_project(ask, repo):
    _, sent, records = await ask(host_ids=[CODEX, AGY])
    assert {r.host_id: r.project_dir for r in sent} == {CODEX: os.path.realpath(repo), AGY: None}
    assert sorted(r["request"]["access"] for r in records) == ["brief", "project"]


@pytest.mark.asyncio
async def test_automatic_choice_skips_a_host_that_cannot_read(ask):
    with patch.object(consultation, "_caller_family", lambda: "anthropic_claude"):
        config = consultation.inference_config.load().config
        object.__setattr__(config, "jobs", {"consult.thorough": inference_config.JobEntry(
            "consult.thorough", "first_answer", (AGY, CODEX))})
        _, sent, _ = await ask(effort="thorough")
    assert [r.host_id for r in sent] == [CODEX]


def test_claude_client_reads_only_an_allowed_project(repo, tmp_path, monkeypatch):
    assert claude_cli_client.TEMP_ROOTS == codex_app_server_client.TEMP_ROOTS
    monkeypatch.setattr(claude_cli_client, "TEMP_ROOTS", ())
    cli = tmp_path / "claude"
    cli.write_text("#!/bin/sh\npwd\necho git-instructions=$CLAUDE_CODE_DISABLE_GIT_INSTRUCTIONS\nprintf '%s\\n' \"$@\"\n")
    cli.chmod(0o755)

    def run(**env):
        out, err = tmp_path / "out", tmp_path / "err"
        with out.open("w") as o, err.open("w") as e:
            code = claude_cli_client.run({"HA_CLI": str(cli), "HA_PROMPT": "q", "PATH": os.environ["PATH"],
                                          **env}, o, e)
        return code, out.read_text().splitlines(), err.read_text()

    code, lines, _ = run(HA_PROJECT_DIR=str(repo), HA_PROJECTS=str(repo))
    assert code == 0 and lines[0] == os.path.realpath(repo)
    assert "--restricted" in lines and "Read,Grep,Glob" in lines and "Read(./**/.git/**)" in lines
    assert "git-instructions=1" in lines
    code, lines, _ = run()
    assert code == 0 and "Read,Grep,Glob" not in lines and lines[0] != os.path.realpath(repo)
    for bad in ({"HA_PROJECT_DIR": str(tmp_path), "HA_PROJECTS": str(repo)}, {"HA_PROJECT_DIR": str(repo)}):
        code, lines, err = run(**bad)
        assert code == 2 and lines == [] and "project" in err
    monkeypatch.setattr(claude_cli_client, "TEMP_ROOTS", (str(repo.parent),))
    code, lines, err = run(HA_PROJECT_DIR=str(repo), HA_PROJECTS=str(repo))
    assert code == 2 and lines == [] and "temporary" in err


def test_codex_client_opens_only_the_project(repo, monkeypatch):
    monkeypatch.setattr(codex_app_server_client, "TEMP_ROOTS", ())
    monkeypatch.setenv("HA_PROJECT_DIR", str(repo))
    monkeypatch.setenv("HA_PROJECTS", str(repo))
    project = codex_app_server_client.project_dir()
    command = " ".join(codex_app_server_client.exec_command("codex", None, project))
    assert f'"{project}"="read"' in command
    assert 'web_search="disabled"' in command and "features.view_image=false" in command
    for denied in ("/.git", "/**/.git/**", "/.env*", "/**/.env*/**", "/**/*.env", "/**/*.env/**",
                   "/**/.unitares/**"):
        assert f'"{project}{denied}"="deny"' in command
    assert str(repo) not in " ".join(codex_app_server_client.exec_command("codex", None))
    monkeypatch.setenv("HA_PROJECTS", "")
    with pytest.raises(ValueError):
        codex_app_server_client.project_dir()


@pytest.mark.asyncio
async def test_adapter_reads_a_project_only_through_a_launch_profile(monkeypatch):
    monkeypatch.delenv("UNITARES_ORCHESTRATOR_PROFILES", raising=False)
    result = await host_adapter.invoke_host_adapter(CODEX, "q", project_dir="/x")
    assert result["dispatch_phase"] == "preflight" and "launch profile" in result["error"]
    request = host_adapter._profile_request(CLAUDE, "q", timeout_s=60, model=None, project_dir="/x")
    assert request["vars"]["HA_PROJECT_DIR"] == "/x"


@pytest.mark.parametrize("details,code,expected", [
    ({"provider_unavailable": {"reason": "quota"}}, "DELEGATED_INFERENCE_FAILED", "provider_quota"),
    ({"provider_unavailable": {"reason": "auth"}}, "INFERENCE_HOST_UNAVAILABLE", "provider_auth"),
    ({"dispatch_phase": "spawn_rejected"}, "INFERENCE_HOST_UNAVAILABLE", "launch_refused"),
    ({"dispatch_phase": "preflight"}, "INFERENCE_HOST_UNAVAILABLE", "not_started"),
    ({"dispatch_phase": "await_timeout"}, "DELEGATED_INFERENCE_TIMEOUT", "no_answer_in_time"),
    ({"dispatch_phase": "await_failed"}, "DELEGATED_INFERENCE_FAILED", "connection_lost"),
    ({"dispatch_phase": "terminal", "exit_status": 1}, "DELEGATED_INFERENCE_FAILED", "cli_error"),
    ({"dispatch_phase": "terminal", "exit_status": 124}, "DELEGATED_INFERENCE_FAILED", "cli_timeout"),
    ({"dispatch_phase": "terminal", "exit_status": 0, "adapter_status": "declined"},
     "DELEGATED_INFERENCE_FAILED", "host_declined"),
    ({"dispatch_phase": "terminal", "exit_status": 0}, "DELEGATED_INFERENCE_FAILED", "unusable_answer"),
    ({}, "MODEL_NOT_CONFIGURED", None),
])
def test_a_failure_records_a_closed_reason(details, code, expected):
    failure = InferenceFailure(message="secret text", code=code, category="system_error", details=details)
    assert consultation._failure_reason(failure) == expected
