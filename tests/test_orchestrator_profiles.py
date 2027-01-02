"""scripts/ops/orchestrator-profiles.py, the launch profiles generator.

The Elixir suite loads ``elixir/agent_orchestrator/test/fixtures/generated_profiles.json``
and runs it (generated_profiles_test.exs); the first test here keeps that
fixture equal to what the generator writes, so the two cannot drift apart.
"""

from __future__ import annotations

import importlib.util
import json
import os
import stat
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "scripts" / "ops" / "orchestrator-profiles.py"
FIXTURE = REPO_ROOT / "elixir" / "agent_orchestrator" / "test" / "fixtures" / "generated_profiles.json"

_spec = importlib.util.spec_from_file_location("orchestrator_profiles", SCRIPT)
gen = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(gen)


def placeholder_document():
    """The fixture: the generator's output for placeholder paths and a server
    with an MCP bearer and no other reviewer settings."""
    from src import dialectic_reviewer_config as rc

    settings = {rc.MCP_BEARER_ENV: "1"}
    fixed, secrets = rc.reviewer_profile_env(settings)
    clis = {"UNITARES_CLAUDE_CLI": "/usr/local/bin/claude",
            "UNITARES_CODEX_CLI": "/usr/local/bin/codex",
            "UNITARES_ANTIGRAVITY_CLI": "/usr/local/bin/agy"}
    return gen.build_profiles(
        repo_root="/srv/unitares", python="/usr/bin/python3", user="operator",
        claude_cli="/usr/local/bin/claude", codex_cli="/usr/local/bin/codex",
        muse_cli="/usr/local/bin/muse", grok_cli="/usr/bin/python3",
        opencode_cli="/usr/local/bin/opencode",
        antigravity_cli="/usr/local/bin/agy", hermes_cli="/usr/local/bin/hermes",
        council_roots=["/srv/repos"],
        reviewer={"fixed": fixed, "secrets": secrets, "clis": clis,
                  "max_runtime_ms": rc.reviewer_max_runtime_ms(settings)},
        build={"roots": ["/srv/builds"], "brief": "/srv/build-brief.md",
               "read_roots": ["/srv/docs"], "mcp_config": None},
        adopt={"state_dir": "/srv/state/pr-adopt"})


def test_fixture_is_the_generator_output_for_placeholder_paths():
    assert FIXTURE.read_text(encoding="utf-8") == gen.render(placeholder_document())


def test_grok_profile_runs_the_sdk_interpreter_not_the_shared_python():
    grok = gen.grok_profile(
        repo_root="/srv/unitares", python="/usr/bin/python3",
        cli="/opt/grok/bin/python3", user="operator",
    )
    assert grok["cmd"] == "/opt/grok/bin/python3"
    assert grok["env"]["set"]["HA_CLI"] == "/opt/grok/bin/python3"
    assert grok["args"][:1] == ["-I"]


def test_grok_profile_runs_shared_python_for_standalone_grok_cli():
    grok = gen.grok_profile(
        repo_root="/srv/unitares", python="/usr/bin/python3",
        cli="/usr/local/bin/grok", user="operator",
    )
    assert grok["cmd"] == "/usr/bin/python3"
    assert grok["env"]["set"]["HA_CLI"] == "/usr/local/bin/grok"
    assert grok["args"][:1] == ["-I"]


def test_write_capable_is_an_attribute_of_the_lanes_that_change_files():
    profiles = placeholder_document()["profiles"]
    marked = sorted(name for name, profile in profiles.items() if "write_capable" in profile)
    assert marked == ["adopt.codex", "build.claude"]
    for name in marked:
        assert profiles[name]["write_capable"] is True
    # Decided where each profile is defined, so it follows the profile and
    # not the name it is registered under.
    assert gen.build_profile(repo_root="/r", python="/p", cli="/a", user="u", roots=["/b"],
                             brief="/x", read_roots=[], mcp_config=None)["write_capable"] is True
    assert gen.adopt_profile(repo_root="/r", python="/p", cli="/c", user="u", backend="codex",
                             state_dir="/s")["write_capable"] is True
    for read_only in (gen.claude_profile(repo_root="/r", python="/p", cli="/a", user="u"),
                      gen.council_profile(repo_root="/r", python="/p", cli="/a", user="u",
                                          lane="claude", roots=["/b"])):
        assert "write_capable" not in read_only


def test_a_generated_file_without_a_write_lane_carries_no_write_capable_field(tmp_path):
    cli = tmp_path / "claude"
    cli.write_text("#!/bin/sh\n")
    cli.chmod(0o700)
    (tmp_path / "server.env").write_text(f"UNITARES_CLAUDE_CLI={cli}\n")
    out = tmp_path / "state" / "profiles.json"
    assert gen.main(["--out", str(out), "--repo-root", str(REPO_ROOT), "--python", sys.executable,
                     "--env-file", str(tmp_path / "server.env")]) == 0
    assert "write_capable" not in out.read_text()


def test_model_pattern_matches_the_client():
    from src.mcp_handlers.support import claude_cli_client
    assert gen.MODEL_PATTERN == claude_cli_client.MODEL_PATTERN.pattern


def test_no_cli_means_no_profile():
    assert gen.build_profiles(repo_root="/r", python="/p", user="u", claude_cli=None)[
        "profiles"] == {}
    only_codex = gen.build_profiles(repo_root="/r", python="/p", user="u", claude_cli=None,
                                    codex_cli="/c")["profiles"]
    assert list(only_codex) == ["host.codex"]


def test_every_client_the_profiles_name_exists_in_this_checkout():
    document = gen.build_profiles(repo_root=str(REPO_ROOT), python=sys.executable, user="u",
                                  claude_cli="/a", codex_cli="/b", antigravity_cli="/c",
                                  hermes_cli="/d")
    for profile in document["profiles"].values():
        assert profile["args"][0] == "-I"
        assert Path(profile["args"][1]).is_file()


def test_agy_prompt_cap_matches_its_client():
    from src.mcp_handlers.support import antigravity_cli_client as agy
    overhead = len(agy.guard_prompt("").encode()) + len(agy.TEXT_ONLY.encode())
    assert gen.AGY_PROMPT_MAX_BYTES == agy.PROMPT_BYTES_LIMIT - overhead


def test_every_prompt_cap_fits_linux_env_string_limit():
    document = gen.build_profiles(repo_root="/r", python="/p", user="u", claude_cli="/a",
                                  codex_cli="/b", antigravity_cli="/c")
    for profile in document["profiles"].values():
        name = "HA_PROMPT" if "HA_PROMPT" in profile["vars"] else "COUNCIL_PROMPT"
        assert len(name) + 1 + profile["vars"][name]["max_bytes"] + 1 <= 131_072


def test_codex_profile_runs_the_exec_fallback_in_client():
    profile = gen.codex_profile(repo_root="/r", python="/p", cli="/c", user="u",
                                app_server=True)
    fixed = profile["env"]["set"]
    assert fixed["HA_CODEX_EXEC_FALLBACK"] == "1"
    assert fixed["HA_SANDBOX"] == "read-only"
    assert fixed["HA_CODEX_APP_SERVER"] == "1"


@pytest.mark.parametrize("value, expected", [(None, True), ("1", True), ("off", False),
                                             ("0", False), ("False", False)])
def test_app_server_switch_reads_like_the_host_adapter(value, expected):
    assert gen.flag_on(value) is expected


def test_no_host_profile_binds_a_secret_or_inherits_an_api_key():
    document = gen.build_profiles(repo_root="/r", python="/p", user="u", claude_cli="/a",
                                  codex_cli="/b", antigravity_cli="/c", hermes_cli="/d")
    assert all(name.startswith(("host.", "council.")) for name in document["profiles"])
    for profile in document["profiles"].values():
        assert "secrets" not in profile["env"]
        assert not any("KEY" in name or "TOKEN" in name for name in profile["env"]["inherit"])


def test_env_file_override_pins_the_symlink_not_its_target(tmp_path):
    target = tmp_path / "versions" / "claude-2.0"
    target.parent.mkdir()
    target.write_text("#!/bin/sh\n")
    target.chmod(0o700)
    link = tmp_path / "claude"
    link.symlink_to(target)
    env_file = tmp_path / "server.env"
    env_file.write_text(f"# comment\nexport UNITARES_CLAUDE_CLI=\"{link}\"\nOTHER=1\n")
    settings = gen.read_env_files([str(env_file)])
    assert gen.find_cli("claude", settings["UNITARES_CLAUDE_CLI"], "/nohome") == str(link)


def test_a_relative_override_is_refused():
    with pytest.raises(SystemExit, match="absolute"):
        gen.find_cli("claude", "bin/claude", "/nohome")


def test_later_env_files_win(tmp_path):
    first, second = tmp_path / "a.env", tmp_path / "b.env"
    first.write_text("UNITARES_CLAUDE_CLI=/a\n")
    second.write_text("UNITARES_CLAUDE_CLI='/b'\n")
    assert gen.read_env_files([str(first), str(second)])["UNITARES_CLAUDE_CLI"] == "/b"


def test_a_missing_env_file_is_a_clear_error(tmp_path):
    with pytest.raises(SystemExit, match="cannot read env file"):
        gen.read_env_files([str(tmp_path / "absent.env")])


def _main(tmp_path, *extra):
    cli = tmp_path / "bin" / "claude"
    cli.parent.mkdir(exist_ok=True)
    cli.write_text("#!/bin/sh\n")
    cli.chmod(0o700)
    env_file = tmp_path / "server.env"
    env_file.write_text(f"UNITARES_CLAUDE_CLI={cli}\n")
    out = tmp_path / "state" / "profiles.json"
    code = gen.main(["--out", str(out), "--repo-root", str(REPO_ROOT),
                     "--python", sys.executable, "--env-file", str(env_file), *extra])
    return code, out, cli


def test_writes_a_private_file_and_leaves_it_alone_when_unchanged(tmp_path, capsys):
    code, out, cli = _main(tmp_path)
    assert code == 0
    assert stat.S_IMODE(out.stat().st_mode) == 0o600
    assert stat.S_IMODE(out.parent.stat().st_mode) == 0o700
    profile = json.loads(out.read_text())["profiles"]["host.claude"]
    assert profile["env"]["set"]["HA_CLI"] == str(cli)
    assert profile["cmd"] == os.path.abspath(sys.executable)
    assert "written" in capsys.readouterr().out

    before = out.stat().st_mtime_ns
    assert _main(tmp_path)[0] == 0
    assert out.stat().st_mtime_ns == before
    assert "unchanged" in capsys.readouterr().out


def test_check_reports_stale_without_writing(tmp_path):
    code, out, _ = _main(tmp_path, "--check")
    assert code == 1
    assert not out.exists()
    _main(tmp_path)
    assert _main(tmp_path, "--check")[0] == 0
    out.write_text("{}\n")
    assert _main(tmp_path, "--check")[0] == 1
    assert out.read_text() == "{}\n"


def test_a_write_records_its_inputs_and_a_replay_uses_them(tmp_path, capsys):
    code, out, cli = _main(tmp_path)
    assert code == 0
    inputs_path = Path(f"{out}{gen.INPUTS_SUFFIX}")
    assert stat.S_IMODE(inputs_path.stat().st_mode) == 0o600
    inputs = json.loads(inputs_path.read_text())
    assert inputs["schema"] == gen.INPUTS_SCHEMA
    assert inputs["out"] == str(out)
    assert inputs["repo_root"] == str(REPO_ROOT)
    assert inputs["env_file"] == [str(tmp_path / "server.env")]
    capsys.readouterr()

    # A replay needs nothing but the record, and finds the file current.
    assert gen.main(["--replay", str(inputs_path), "--check"]) == 0
    assert "is current" in capsys.readouterr().out

    # An input changes (the CLI override moves): the loaded file is stale,
    # and --check says so without writing.
    moved = tmp_path / "bin" / "claude-moved"
    moved.write_text("#!/bin/sh\n")
    moved.chmod(0o700)
    (tmp_path / "server.env").write_text(f"UNITARES_CLAUDE_CLI={moved}\n")
    before = out.read_text()
    assert gen.main(["--replay", str(inputs_path), "--check"]) == 1
    assert "is stale" in capsys.readouterr().out
    assert out.read_text() == before

    # A replay without --check regenerates it.
    assert gen.main(["--replay", str(inputs_path)]) == 0
    assert json.loads(out.read_text())["profiles"]["host.claude"]["env"]["set"]["HA_CLI"] == str(moved)


def test_a_replay_refuses_a_record_it_cannot_read(tmp_path):
    bad = tmp_path / "p.json.inputs.json"
    bad.write_text(json.dumps({"schema": "something.else"}))
    with pytest.raises(SystemExit, match="is not"):
        gen.main(["--replay", str(bad), "--check"])
    bad.write_text(json.dumps({"schema": gen.INPUTS_SCHEMA, "out": "", "repo_root": "/r",
                               "python": "/p"}))
    with pytest.raises(SystemExit, match="out must be"):
        gen.main(["--replay", str(bad), "--check"])


def test_out_is_required_without_a_replay():
    with pytest.raises(SystemExit):
        gen.main(["--repo-root", str(REPO_ROOT)])


def test_refuses_a_directory_others_can_write(tmp_path):
    shared = tmp_path / "state"
    shared.mkdir()
    shared.chmod(0o777)
    with pytest.raises(SystemExit, match="writable by group or others"):
        _main(tmp_path)


def test_refuses_a_root_that_is_not_a_checkout(tmp_path):
    with pytest.raises(SystemExit, match="not a UNITARES checkout"):
        gen.main(["--out", str(tmp_path / "p.json"), "--repo-root", str(tmp_path)])


def test_never_reads_its_own_environment(tmp_path, monkeypatch):
    # start.sh sources the secrets file before running the generator.
    monkeypatch.setenv("UNITARES_CLAUDE_CLI", "/from/the/environment")
    code, out, cli = _main(tmp_path)
    assert code == 0
    assert "/from/the/environment" not in out.read_text()


def test_right_text_with_a_loose_mode_is_rewritten_private(tmp_path, capsys):
    _, out, _ = _main(tmp_path)
    out.chmod(0o666)
    assert _main(tmp_path)[0] == 0
    assert stat.S_IMODE(out.stat().st_mode) == 0o600
    assert "written" in capsys.readouterr().out.splitlines()[-1]


def test_a_symlink_in_place_of_the_file_is_replaced(tmp_path):
    _, out, _ = _main(tmp_path)
    elsewhere = tmp_path / "elsewhere.json"
    elsewhere.write_text(out.read_text())
    out.unlink()
    out.symlink_to(elsewhere)
    assert _main(tmp_path)[0] == 0
    assert not out.is_symlink()



# --- the dialectic.reviewer profile ------------------------------------------

from src import dialectic_reviewer_config as rc  # noqa: E402


def test_settings_keep_only_used_names_and_credentials_only_as_presence():
    sources = [{"UNITARES_DIALECTIC_REVIEWER_HOST": "codex", "AGENT_ORCHESTRATOR_BEARER_TOKEN": "t0ken-abc",
                rc.MCP_BEARER_ENV: "s3cret-bearer", "UNRELATED": "x"},
               {"UNITARES_DIALECTIC_REVIEWER_HOST": "claude"}]
    settings = gen.server_settings(sources, rc.REVIEWER_PROFILE_SETTINGS, (rc.MCP_BEARER_ENV,))
    assert settings == {"UNITARES_DIALECTIC_REVIEWER_HOST": "claude", rc.MCP_BEARER_ENV: "1"}


def test_reviewer_profile_env_binds_credentials_by_name_only():
    fixed, secrets = rc.reviewer_profile_env({
        rc.MCP_BEARER_ENV: "1",
        "UNITARES_DIALECTIC_EXTERNAL_BASE_URL": "https://example.invalid/v1",
        "UNITARES_DIALECTIC_EXTERNAL_API_KEY_ENV": "EXAMPLE_API_KEY",
        "UNITARES_DIALECTIC_CODEX_TIMEOUT_S": "inf",
        "UNITARES_GOVERNANCE_URL": "http://127.0.0.1:8767",
    })
    assert secrets == {rc.MCP_BEARER_ENV: rc.MCP_BEARER_ENV, "EXAMPLE_API_KEY": "EXAMPLE_API_KEY"}
    assert rc.MCP_BEARER_ENV not in fixed
    assert fixed["UNITARES_DIALECTIC_CODEX_TIMEOUT_S"] == "420"  # unusable -> default
    assert fixed["UNITARES_GOVERNANCE_URL"] == "http://127.0.0.1:8767/mcp/"


def test_no_external_key_is_bound_without_an_external_host():
    _, secrets = rc.reviewer_profile_env({"UNITARES_DIALECTIC_EXTERNAL_API_KEY_ENV": "EXAMPLE_API_KEY"})
    assert secrets == {}


@pytest.mark.parametrize("name", ["not a name", "UNITARES_DIALECTIC_REVIEWER_HOST"])
def test_a_bad_external_key_name_is_refused(name):
    with pytest.raises(ValueError, match="must name an environment variable"):
        rc.reviewer_profile_env({"UNITARES_DIALECTIC_EXTERNAL_BASE_URL": "https://e.invalid/v1",
                                 "UNITARES_DIALECTIC_EXTERNAL_API_KEY_ENV": name,
                                 "UNITARES_DIALECTIC_REVIEWER_HOST": "codex"})


def test_reviewer_profile_takes_only_a_session_id():
    profile = placeholder_document()["profiles"]["dialectic.reviewer"]
    assert list(profile["vars"]) == ["DIALECTIC_SESSION_ID"]
    assert profile["vars"]["DIALECTIC_SESSION_ID"]["required"] is True
    fixed = profile["env"]["set"]
    assert fixed["DIALECTIC_REVIEWER_FROM_SESSION"] == "1"
    assert "UNITARES_DIALECTIC_REVIEWER_HOSTS_ERROR" in fixed
    assert not any(name.startswith("DIALECTIC_THESIS") for name in fixed)
    assert profile["lineage"] == "none"
    assert profile["lease"] is False  # reviewer manages its own attested presence lease via gov-mcp
    assert profile["args"] == ["-s", "-m", "agents.dialectic_reviewer"]


def test_reviewer_lifetime_matches_the_server(monkeypatch):
    from src.mcp_handlers.dialectic import orchestrator_dispatch as od

    for wait in (None, "120", "-5", "inf"):
        if wait is None:
            monkeypatch.delenv("UNITARES_DIALECTIC_CONTINUATION_WAIT_S", raising=False)
        else:
            monkeypatch.setenv("UNITARES_DIALECTIC_CONTINUATION_WAIT_S", wait)
        monkeypatch.setenv("UNITARES_DIALECTIC_REVIEWER_HOSTS", "codex,external")
        monkeypatch.delenv("UNITARES_INFERENCE_HOSTS_FILE", raising=False)
        settings = {k: v for k, v in os.environ.items() if k in rc.REVIEWER_PROFILE_SETTINGS}
        assert rc.reviewer_max_runtime_ms(settings) == od._reviewer_max_runtime_ms()


_JOB_FILE = ("version: 1\nhosts:\n  claude:host-adapter: { enabled: false }\n"
             "jobs:\n  dialectic_reviewer: { prefer: [claude:host-adapter, "
             "antigravity:host-adapter, codex:host-adapter] }\n")


@pytest.mark.parametrize("hosts, host, hosts_file", [
    ("codex,antigravity", "", None), ("", "claude", None), ("", "", None),
    ("claude", "", _JOB_FILE),                       # the job wins over the setting
    ("claude", "", "version: 1\nhosts: {bad\n"),   # a file that does not load
])
def test_the_profile_fixes_the_hosts_the_server_would_send(monkeypatch, tmp_path, hosts, host,
                                                           hosts_file):
    from src import inference_config
    from src.mcp_handlers.dialectic import orchestrator_dispatch as od

    if hosts_file is None:
        monkeypatch.delenv(inference_config.HOSTS_FILE_ENV, raising=False)
    else:
        path = tmp_path / "inference.yaml"
        path.write_text(hosts_file)
        path.chmod(0o600)
        monkeypatch.setenv(inference_config.HOSTS_FILE_ENV, str(path))
    inference_config._cache.update(key=None, result=None)
    monkeypatch.setenv("UNITARES_DIALECTIC_REVIEWER_HOSTS", hosts)
    monkeypatch.setenv("UNITARES_DIALECTIC_REVIEWER_HOST", host)
    keys = ("UNITARES_DIALECTIC_REVIEWER_HOSTS", "UNITARES_DIALECTIC_REVIEWER_HOST",
            rc.REVIEWER_HOSTS_ERROR_ENV)
    sent = {k: od._build_spec("s", {"root_cause": "r"}, None)["env"][k] for k in keys}

    fixed, _ = rc.reviewer_profile_env(dict(os.environ))
    assert {k: fixed[k] for k in keys} == sent
    inference_config._cache.update(key=None, result=None)


def test_the_profile_starts_the_reviewer_in_an_empty_environment(tmp_path):
    """cmd, args, cd and PYTHONPATH import the reviewer with nothing inherited
    but the profile's list. Governance is unreachable here, so it must reach
    its session read and fail that loudly (exit 1), not fail to import."""
    import subprocess

    fixed, _ = rc.reviewer_profile_env({"UNITARES_GOVERNANCE_URL": "http://127.0.0.1:9/mcp/"})
    profile = gen.reviewer_profile(repo_root=str(REPO_ROOT), python=sys.executable, user="u",
                                   fixed=fixed, secrets={}, max_runtime_ms=1, clis={})
    env = {k: os.environ[k] for k in profile["env"]["inherit"] if k in os.environ}
    env.update(profile["env"]["set"], DIALECTIC_SESSION_ID="0123456789abcdef")
    proc = subprocess.run([profile["cmd"], *profile["args"]], cwd=profile["cd"], env=env,
                          capture_output=True, text=True, timeout=120)
    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert "could not read session 0123456789abcdef" in proc.stdout



def test_the_default_external_key_variable_is_the_reviewers():
    from agents.dialectic_reviewer import host_backends
    assert rc.DEFAULT_EXTERNAL_KEY_ENV == host_backends._DEFAULT_KEY_ENV


def test_the_default_external_key_is_bound_when_the_server_has_it():
    external = {"UNITARES_DIALECTIC_EXTERNAL_BASE_URL": "https://e.invalid/v1"}
    _, secrets = rc.reviewer_profile_env({**external, rc.DEFAULT_EXTERNAL_KEY_ENV: "1"})
    assert secrets == {rc.DEFAULT_EXTERNAL_KEY_ENV: rc.DEFAULT_EXTERNAL_KEY_ENV}
    # A keyless endpoint binds nothing, so the profile is not left unconfigured.
    assert rc.reviewer_profile_env(external)[1] == {}


def test_the_generator_keeps_the_default_key_only_as_presence(tmp_path):
    settings = gen.server_settings(
        [{rc.DEFAULT_EXTERNAL_KEY_ENV: "sk-live-value", "UNITARES_DIALECTIC_EXTERNAL_BASE_URL": "https://e.invalid/v1"}],
        rc.REVIEWER_PROFILE_SETTINGS, (rc.MCP_BEARER_ENV, rc.DEFAULT_EXTERNAL_KEY_ENV))
    assert settings[rc.DEFAULT_EXTERNAL_KEY_ENV] == "1"
    fixed, secrets = rc.reviewer_profile_env(settings)
    assert "sk-live-value" not in json.dumps([fixed, secrets])
    assert rc.DEFAULT_EXTERNAL_KEY_ENV in secrets



def test_the_reviewer_inherits_what_its_cli_allowlist_passes():
    from agents.dialectic_reviewer import host_backends
    assert set(gen.REVIEWER_INHERIT) == set(host_backends._CLI_ENV_ALLOWLIST) - {"USER"}
    profile = placeholder_document()["profiles"]["dialectic.reviewer"]
    assert profile["env"]["inherit"] == list(gen.REVIEWER_INHERIT)
    assert profile["env"]["set"]["USER"] == "operator"


# --- council lanes ---------------------------------------------------------

def _council(roots=("/srv/repos",)):
    return gen.build_profiles(repo_root="/r", python="/p", user="u", claude_cli="/a",
                              codex_cli="/b", antigravity_cli="/c",
                              council_roots=list(roots))["profiles"]


def test_council_lanes_need_a_root_except_agy():
    without = gen.build_profiles(repo_root="/r", python="/p", user="u", claude_cli="/a",
                                 codex_cli="/b", antigravity_cli="/c")["profiles"]
    assert [n for n in without if n.startswith("council.")] == ["council.agy"]
    assert {"council.claude", "council.codex", "council.agy"} <= set(_council())


def test_council_lanes_fix_the_lane_cli_and_roots():
    profiles = _council(["/srv/a", "/srv/b"])
    for lane, cli in (("claude", "/a"), ("codex", "/b"), ("agy", "/c")):
        profile = profiles[f"council.{lane}"]
        assert profile["args"] == ["-I", os.path.join("/r", gen.COUNCIL_CLIENT)]
        assert profile["env"]["set"]["COUNCIL_LANE"] == lane
        assert profile["env"]["set"]["COUNCIL_CLI"] == cli
        assert profile["lineage"] == "none" and profile["lease"] is False
        assert "cd" not in profile and "secrets" not in profile["env"]
    assert profiles["council.claude"]["env"]["set"]["COUNCIL_ROOTS"] == os.pathsep.join(
        ["/srv/a", "/srv/b"])
    assert "COUNCIL_ROOTS" not in profiles["council.agy"]["env"]["set"]


def test_council_variables_are_the_prompt_dir_and_model_only():
    profiles = _council()
    assert set(profiles["council.claude"]["vars"]) == {"COUNCIL_PROMPT", "COUNCIL_DIR"}
    assert set(profiles["council.codex"]["vars"]) == {"COUNCIL_PROMPT", "COUNCIL_DIR",
                                                      "COUNCIL_MODEL"}
    assert set(profiles["council.agy"]["vars"]) == {"COUNCIL_PROMPT", "COUNCIL_MODEL"}
    assert profiles["council.codex"]["vars"]["COUNCIL_DIR"]["required"] is True


def test_council_agy_prompt_cap_matches_its_client():
    from src.mcp_handlers.support import antigravity_cli_client as agy
    from src.mcp_handlers.support import council_lane_client as council
    overhead = len(agy.guard_prompt("").encode()) + len(council.AGY_TEXT_ONLY.encode())
    assert gen.COUNCIL_AGY_PROMPT_MAX_BYTES == council.AGY_ARG_LIMIT - overhead
    assert council.AGY_ARG_LIMIT == agy.PROMPT_BYTES_LIMIT


def test_council_model_pattern_matches_the_client():
    from src.mcp_handlers.support import council_lane_client as council
    assert gen.MODEL_PATTERN == council.MODEL_PATTERN.pattern


@pytest.mark.parametrize("root", ["/", "~", "HOME_PARENT"])
def test_a_council_root_holding_the_home_directory_is_refused(tmp_path, root):
    home = tmp_path / "home" / "op"
    home.mkdir(parents=True)
    entry = {"~": str(home), "HOME_PARENT": str(home.parent)}.get(root, root)
    with pytest.raises(SystemExit, match="contains the home directory"):
        gen.council_roots([entry], str(home))


def test_council_roots_resolve_symlinks_and_refuse_relative_or_missing(tmp_path):
    real = tmp_path / "repos"
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real)
    home = str(tmp_path / "home")
    assert gen.council_roots([str(link), str(real)], home) == [os.path.realpath(real)]
    with pytest.raises(SystemExit, match="absolute"):
        gen.council_roots(["repos"], home)
    with pytest.raises(SystemExit, match="not a directory"):
        gen.council_roots([str(tmp_path / "missing")], home)


def test_main_writes_council_lanes_for_a_root(tmp_path):
    repos = tmp_path / "repos"
    repos.mkdir()
    code, out, _ = _main(tmp_path, "--council-root", str(repos))
    assert code == 0
    profiles = json.loads(out.read_text())["profiles"]
    assert profiles["council.claude"]["env"]["set"]["COUNCIL_ROOTS"] == os.path.realpath(repos)


# ---------- the build lane ----------

def _build(**overrides):
    build = {"roots": ["/srv/builds"], "brief": "/srv/brief.md", "read_roots": [],
             "mcp_config": None}
    build.update(overrides)
    return gen.build_profiles(repo_root="/r", python="/p", user="u", claude_cli="/a",
                              build=build)["profiles"]["build.claude"]


def test_the_build_lane_is_omitted_without_a_request_or_a_claude_cli():
    assert "build.claude" not in gen.build_profiles(repo_root="/r", python="/p", user="u",
                                                    claude_cli="/a")["profiles"]
    assert "build.claude" not in gen.build_profiles(
        repo_root="/r", python="/p", user="u", claude_cli=None, codex_cli="/b",
        build={"roots": ["/srv/b"], "brief": "/srv/x", "read_roots": [], "mcp_config": None},
    )["profiles"]


def test_the_build_lane_fixes_cli_roots_brief_and_limits():
    profile = _build(read_roots=["/srv/docs", "/srv/logs"], mcp_config="/srv/mcp.json")
    assert profile["args"] == ["-I", os.path.join("/r", gen.BUILD_CLIENT)]
    fixed = profile["env"]["set"]
    assert fixed["BUILD_CLI"] == "/a" and fixed["BUILD_BRIEF"] == "/srv/brief.md"
    assert fixed["BUILD_ROOTS"] == "/srv/builds"
    assert fixed["BUILD_READ_ROOTS"] == os.pathsep.join(["/srv/docs", "/srv/logs"])
    assert fixed["BUILD_MCP_CONFIG"] == "/srv/mcp.json"
    assert profile["lineage"] == "caller" and profile["lease"] is False
    assert profile["max_concurrent"] == 1
    assert profile["max_runtime_ms"] == gen.BUILD_MAX_RUNTIME_MS
    assert "secrets" not in profile["env"] and "cd" not in profile
    assert "BUILD_READ_ROOTS" not in _build()["env"]["set"]
    assert "BUILD_MCP_CONFIG" not in _build()["env"]["set"]


def test_the_build_lane_takes_only_a_directory_and_a_model():
    variables = _build()["vars"]
    assert set(variables) == {"BUILD_DIR", "BUILD_MODEL"}
    assert variables["BUILD_DIR"]["required"] is True
    assert "required" not in variables["BUILD_MODEL"]


def test_build_model_pattern_matches_the_client():
    from src.mcp_handlers.support import build_lane_client as build
    assert gen.MODEL_PATTERN == build.MODEL_PATTERN.pattern


def test_the_client_deadline_sits_inside_the_profile_ceiling():
    from src.mcp_handlers.support import build_lane_client as build
    assert build.DEADLINE_S * 1000 < gen.BUILD_MAX_RUNTIME_MS


def _build_main(tmp_path, *extra):
    cli = tmp_path / "bin" / "claude"
    cli.parent.mkdir(exist_ok=True)
    cli.write_text("#!/bin/sh\n")
    cli.chmod(0o700)
    (tmp_path / "server.env").write_text(f"UNITARES_CLAUDE_CLI={cli}\n")
    out = tmp_path / "state" / "profiles.json"
    code = gen.main(["--out", str(out), "--repo-root", str(REPO_ROOT), "--python",
                     sys.executable, "--env-file", str(tmp_path / "server.env"), *extra])
    return code, out


def test_build_inputs_are_recorded_and_replayed(tmp_path, capsys):
    root = tmp_path / "wt"
    root.mkdir()
    brief = tmp_path / "BRIEF.md"
    brief.write_text("build\n")
    docs = tmp_path / "docs"
    docs.mkdir()
    code, out = _build_main(tmp_path, "--build-root", str(root), "--build-brief", str(brief),
                            "--build-read-root", str(docs))
    assert code == 0
    document = json.loads(out.read_text())
    assert document["profiles"]["build.claude"]["env"]["set"]["BUILD_BRIEF"] == \
        os.path.realpath(brief)
    inputs = json.loads(Path(f"{out}{gen.INPUTS_SUFFIX}").read_text())
    assert inputs["build_root"] == [str(root)]
    assert inputs["build_brief"] == str(brief)
    assert inputs["build_read_root"] == [str(docs)]
    assert "build_mcp_config" not in inputs
    capsys.readouterr()
    assert gen.main(["--replay", f"{out}{gen.INPUTS_SUFFIX}", "--check"]) == 0


def test_a_record_without_build_keys_still_replays(tmp_path, capsys):
    code, out = _build_main(tmp_path)
    assert code == 0
    inputs_path = Path(f"{out}{gen.INPUTS_SUFFIX}")
    assert "build_root" not in json.loads(inputs_path.read_text())
    assert gen.main(["--replay", str(inputs_path), "--check"]) == 0
    assert "build.claude" not in json.loads(out.read_text())["profiles"]


def test_a_named_but_missing_build_input_is_an_error_not_an_omission(tmp_path):
    root = tmp_path / "wt"
    root.mkdir()
    with pytest.raises(SystemExit, match="not a file"):
        _build_main(tmp_path, "--build-root", str(root), "--build-brief",
                    str(tmp_path / "missing.md"))
    brief = tmp_path / "BRIEF.md"
    brief.write_text("build\n")
    with pytest.raises(SystemExit, match="not a directory"):
        _build_main(tmp_path, "--build-root", str(tmp_path / "missing"), "--build-brief",
                    str(brief))
    with pytest.raises(SystemExit, match="both"):
        _build_main(tmp_path, "--build-brief", str(brief))


@pytest.mark.parametrize("root", ["/", "~"])
def test_a_build_root_holding_the_home_directory_is_refused(tmp_path, root):
    brief = tmp_path / "BRIEF.md"
    brief.write_text("build\n")
    with pytest.raises(SystemExit, match="home directory"):
        _build_main(tmp_path, "--build-root", root, "--build-brief", str(brief))


# ---------- the PR adoption lane ----------

ADOPT = {"state_dir": "/srv/state/pr-adopt"}


def _adopt(**overrides):
    return gen.build_profiles(repo_root="/r", python="/p", user="u", claude_cli="/a",
                              codex_cli="/c", antigravity_cli="/g",
                              adopt={**ADOPT, **overrides})["profiles"]


def test_the_adopt_lane_is_one_codex_profile_and_never_a_claude_or_agy_one():
    # agy needs the login keychain and network access, which put the
    # operator's GitHub credential in reach of a run; there is no lane for it.
    profiles = _adopt()
    assert [name for name in profiles if name.startswith("adopt.")] == ["adopt.codex"]
    assert list(gen.ADOPT_BACKENDS) == ["codex"]
    no_codex = gen.build_profiles(repo_root="/r", python="/p", user="u", claude_cli="/a",
                                  antigravity_cli="/g", adopt=ADOPT)["profiles"]
    assert not any(name.startswith("adopt.") for name in no_codex)
    without = gen.build_profiles(repo_root="/r", python="/p", user="u", claude_cli="/a",
                                 codex_cli="/c", antigravity_cli="/g")["profiles"]
    assert not any(name.startswith("adopt.") for name in without)


def test_the_adopt_lane_caps_are_one_at_a_time_four_an_hour_thirty_minutes():
    profile = _adopt()["adopt.codex"]
    assert profile["max_concurrent"] == 1
    assert profile["max_per_hour"] == 4
    assert profile["max_runtime_ms"] == 1_800_000
    assert profile["lineage"] == "none" and profile["lease"] is False
    assert profile["args"] == ["-I", "/r/src/mcp_handlers/support/adopt_lane_client.py"]


def test_the_adopt_lane_fixes_everything_but_three_required_variables():
    profile = _adopt()["adopt.codex"]
    assert profile["env"]["set"] == {
        "ADOPT_BACKEND": "codex", "ADOPT_CLI": "/c", "ADOPT_STATE_DIR": "/srv/state/pr-adopt",
        "ADOPT_BRIEF": "/r/docs/operations/adopt-lane-brief.md", "USER": "u"}
    assert "secrets" not in profile["env"]
    assert profile["env"]["inherit"] == ["HOME", "PATH", "LANG", "TMPDIR", "CODEX_HOME"]
    assert sorted(profile["vars"]) == ["ADOPT_BASE_REF", "ADOPT_BLOCKER", "ADOPT_RUN_DIR"]
    for spec in profile["vars"].values():
        assert spec["required"] is True and spec["pattern"]


def _accepts(name, value, **overrides):
    import re
    pattern = _adopt(**overrides)["adopt.codex"]["vars"][name]["pattern"]
    # As the orchestrator anchors it (profiles/schema.ex compile_pattern).
    return re.search(r"\A(?:" + pattern + r")\Z", value) is not None


@pytest.mark.parametrize("name, value", [
    ("ADOPT_RUN_DIR", "/srv/state/pr-adopt/runs/20261204T100000Z-3491"),
    ("ADOPT_RUN_DIR", "/srv/state/pr-adopt/runs/run_a.b-7"),
    ("ADOPT_BASE_REF", "origin/master"),
    ("ADOPT_BASE_REF", "origin/release/4.1"),
    ("ADOPT_BLOCKER", "conflict"), ("ADOPT_BLOCKER", "behind"),
    ("ADOPT_BLOCKER", "failing_check"),
])
def test_adopt_variables_accepted(name, value):
    assert _accepts(name, value)


@pytest.mark.parametrize("name, value", [
    ("ADOPT_RUN_DIR", "/srv/state/pr-adopt/runs/"),
    ("ADOPT_RUN_DIR", "/srv/state/pr-adopt/runs/a/"),
    ("ADOPT_RUN_DIR", "/srv/state/pr-adopt/runs/a/repo"),
    ("ADOPT_RUN_DIR", "/srv/state/pr-adopt/runs/a b"),
    ("ADOPT_RUN_DIR", "/srv/state/pr-adopt/runs/a\n"),
    ("ADOPT_RUN_DIR", "/srv/state/pr-adopt/mirrors/o/r.git"),
    ("ADOPT_RUN_DIR", "/srv/state/pr-adoptx/runs/a"),
    ("ADOPT_RUN_DIR", "/srv/state/pr-adopt/runs/a#b"),
    ("ADOPT_RUN_DIR", "/etc"),
    ("ADOPT_BASE_REF", "master"), ("ADOPT_BASE_REF", "origin/"),
    ("ADOPT_BASE_REF", "upstream/master"), ("ADOPT_BASE_REF", "origin/a b"),
    ("ADOPT_BASE_REF", "origin/x;y"), ("ADOPT_BASE_REF", "--force"),
    ("ADOPT_BASE_REF", "origin/x\n"),
    ("ADOPT_BLOCKER", "stale"), ("ADOPT_BLOCKER", "behind "), ("ADOPT_BLOCKER", ""),
    ("ADOPT_BLOCKER", "conflict|behind"), ("ADOPT_BLOCKER", "xbehind"),
    ("ADOPT_BLOCKER", "also rewrite the tests"),
])
def test_adopt_variables_refused(name, value):
    assert not _accepts(name, value)


def test_an_adopt_state_dir_with_pattern_characters_is_matched_literally():
    odd = {"state_dir": "/srv/st[a]te+(x)"}
    assert _accepts("ADOPT_RUN_DIR", "/srv/st[a]te+(x)/runs/r", **odd)
    assert not _accepts("ADOPT_RUN_DIR", "/srv/state+(x)/runs/r", **odd)


def test_adopt_inputs_are_recorded_and_replayed(tmp_path, capsys):
    cli = tmp_path / "bin" / "codex"
    cli.parent.mkdir()
    cli.write_text("#!/bin/sh\n")
    cli.chmod(0o700)
    (tmp_path / "server.env").write_text(f"UNITARES_CODEX_CLI={cli}\n")
    state = tmp_path / "state" / "pr-adopt"  # the broker creates it later
    out = tmp_path / "out" / "profiles.json"
    args = ["--out", str(out), "--repo-root", str(REPO_ROOT), "--python", sys.executable,
            "--env-file", str(tmp_path / "server.env")]
    assert gen.main([*args, "--adopt-state-dir", str(state)]) == 0
    profiles = json.loads(out.read_text())["profiles"]
    assert "adopt.agy" not in profiles
    profile = profiles["adopt.codex"]
    fixed = profile["env"]["set"]
    assert fixed["ADOPT_STATE_DIR"] == os.path.realpath(state) and "ADOPT_ROOT" not in fixed
    assert fixed["ADOPT_BRIEF"] == str(REPO_ROOT / "docs" / "operations" / "adopt-lane-brief.md")
    assert Path(fixed["ADOPT_BRIEF"]).is_file() and Path(profile["args"][1]).is_file()
    assert (profile["max_concurrent"], profile["max_per_hour"],
            profile["max_runtime_ms"]) == (1, 4, 1_800_000)
    inputs_path = Path(f"{out}{gen.INPUTS_SUFFIX}")
    inputs = json.loads(inputs_path.read_text())
    assert inputs["adopt_state_dir"] == str(state) and "adopt_root" not in inputs
    assert gen.main(["--replay", str(inputs_path), "--check"]) == 0
    assert "current" in capsys.readouterr().out
    # Without the setting the lane goes, and the record says nothing of it.
    assert gen.main(args) == 0
    assert not any(n.startswith("adopt.") for n in json.loads(out.read_text())["profiles"])
    assert "adopt_state_dir" not in json.loads(inputs_path.read_text())


def test_an_unusable_adopt_state_dir_is_an_error(tmp_path):
    out = tmp_path / "out" / "profiles.json"
    args = ["--out", str(out), "--repo-root", str(REPO_ROOT), "--python", sys.executable]
    with pytest.raises(SystemExit, match="absolute"):
        gen.main([*args, "--adopt-state-dir", "relative/state"])
    with pytest.raises(SystemExit, match="home directory"):
        gen.main([*args, "--adopt-state-dir", os.path.expanduser("~")])
    assert not out.exists()


def test_hermes_home_from_env_file_is_fixed_and_replays_without_ambient_env(tmp_path, monkeypatch, capsys):
    custom_home = tmp_path / "custom-hermes"
    bin_dir = custom_home / "hermes-agent" / ".hermes" / "bin"
    bin_dir.mkdir(parents=True)
    cli = bin_dir / "hermes"
    cli.write_text("#!/bin/sh\n")
    cli.chmod(0o700)

    env_file = tmp_path / "server.env"
    env_file.write_text(f"HERMES_HOME={custom_home}\n")
    out = tmp_path / "out" / "profiles.json"

    # Ambient HERMES_HOME must not affect generation or replay.
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "ignored-ambient"))
    assert gen.main([
        "--out", str(out),
        "--repo-root", str(REPO_ROOT),
        "--python", sys.executable,
        "--env-file", str(env_file),
    ]) == 0
    profile = json.loads(out.read_text())["profiles"]["host.hermes"]
    assert profile["env"]["set"]["HA_CLI"] == os.path.abspath(cli)
    assert profile["env"]["set"]["HERMES_HOME"] == os.path.abspath(custom_home)
    assert "HERMES_HOME" not in profile["env"]["inherit"]

    inputs_path = Path(f"{out}{gen.INPUTS_SUFFIX}")
    monkeypatch.delenv("HERMES_HOME", raising=False)
    capsys.readouterr()
    assert gen.main(["--replay", str(inputs_path), "--check"]) == 0
    assert "current" in capsys.readouterr().out
