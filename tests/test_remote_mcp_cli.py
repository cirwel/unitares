"""Offline checks for the installed remote CLI and the real Compose overlay."""

import base64
import io
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys

import httpx
import pytest
from dotenv import dotenv_values

from unitares import cli, remote

ROOT = Path(__file__).resolve().parents[1]
HOST = "gov.example.org"
ORIGIN = "https://" + HOST
URL = ORIGIN + "/mcp"
PRM = ORIGIN + "/.well-known/oauth-protected-resource/mcp"
ISSUER = ORIGIN + "/.well-known/oauth-authorization-server"
TOKEN = "test-only-token-42"
REPLY = {
    "id": "doctor", "jsonrpc": "2.0",
    "result": {"protocolVersion": "2025-06-18", "capabilities": {},
               "serverInfo": {"name": "unitares", "version": "1"}},
}


def _run(monkeypatch, *args):
    monkeypatch.setattr(sys, "path", sys.path.copy())
    monkeypatch.setattr(sys, "argv", ["unitares", *args])
    return cli.main()


def _undecodable_token():
    return io.TextIOWrapper(io.BytesIO(TOKEN.encode() + b"\xff\n"), encoding="utf-8", errors="strict")


@pytest.mark.parametrize("args", [[], ["connect"], ["doctor"]])
def test_normal_help_mentions_remote_without_starting_services(monkeypatch, capsys, args):
    with pytest.raises(SystemExit) as exc:
        _run(monkeypatch, *args, "--help")
    assert exc.value.code == 0
    out = capsys.readouterr().out
    assert "unitares doctor" in out and "--remote HTTPS_MCP_URL" in out
    if args != ["doctor"]:
        assert "connect --remote" in out


@pytest.mark.parametrize("args", [[], ["--json"], ["--with-token"], [URL]])
def test_doctor_without_a_target_shows_remote_usage_when_no_local_doctor(monkeypatch, capsys, args):
    from src import local_install

    monkeypatch.delattr(local_install, "doctor", raising=False)
    monkeypatch.setattr(local_install, "cli_main", lambda: pytest.fail("entered local installer"))
    with pytest.raises(SystemExit) as exc:
        _run(monkeypatch, "doctor", *args)
    assert exc.value.code == 2
    assert "unitares doctor" in capsys.readouterr().err


def test_local_doctor_and_its_help_remain_available_when_installed(monkeypatch, capsys):
    from src import local_install

    def local_main():
        print("local diagnostics")
        return 0

    monkeypatch.setattr(local_install, "doctor", lambda: None, raising=False)
    monkeypatch.setattr(local_install, "cli_main", local_main)
    assert _run(monkeypatch, "doctor", "--json") == 0
    assert _run(monkeypatch, "doctor", "--help") == 0
    out = capsys.readouterr().out
    assert out.count("local diagnostics") == 2
    assert "doctor --remote" in out
    assert _run(monkeypatch, "doctor", "--remote", "http://localhost/mcp") == 1
    assert "local diagnostics" not in capsys.readouterr().out
    with pytest.raises(SystemExit) as exc:
        _run(monkeypatch, "doctor", "--with-token")
    assert exc.value.code == 2
    assert "--remote" in capsys.readouterr().err


@pytest.fixture
def wire(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("UNITARES_MCP_BEARER_TOKEN", "ambient-must-stay-local")
    monkeypatch.setattr(sys, "stdin", io.StringIO(TOKEN + "\n"))
    steps = [
        httpx.Response(401, headers={"WWW-Authenticate": f'Bearer resource_metadata="{PRM}"'}),
        httpx.Response(200, json={"resource": URL, "authorization_servers": [ORIGIN]}),
        httpx.Response(200, json={
            "issuer": ORIGIN, "authorization_endpoint": ORIGIN + "/authorize",
            "token_endpoint": ORIGIN + "/token", "code_challenge_methods_supported": ["S256"],
        }),
        httpx.Response(200, json=REPLY),
    ]
    requests = []

    def respond(request):
        requests.append(request)
        response = steps.pop(0)
        if isinstance(response, BaseException):
            raise response
        return response

    original = httpx.Client

    def client(**kwargs):
        assert kwargs["trust_env"] is False and kwargs["follow_redirects"] is False
        assert kwargs.get("verify", True) is True
        return original(transport=httpx.MockTransport(respond), **kwargs)

    monkeypatch.setattr(httpx, "Client", client)
    yield requests, steps
    assert not list(tmp_path.iterdir())
    for request in requests[:3]:
        assert "Authorization" not in request.headers


def test_remote_doctor_unauthenticated_is_partial(wire, monkeypatch, capsys):
    requests, _ = wire
    assert _run(monkeypatch, "doctor", "--remote", URL, "--json") == 2
    report = json.loads(capsys.readouterr().out)
    assert report["status"] == "partial"
    assert [str(r.url) for r in requests] == [URL, PRM, ISSUER]
    assert sys.stdin.tell() == 0


@pytest.mark.parametrize("challenges", [
    [f'Bearer resource_metadata="{PRM}" , scope="mcp"'],
    ['Bearer realm="unitares"', f'Bearer resource_metadata="{PRM}"'],
    ['Basic realm="proxy"', f'bEaReR   RESOURCE_METADATA = "{PRM}"'],
    [f'Basic realm="a, b", Bearer realm="mcp", resource_metadata="{PRM}"'],
    [f'Bearer realm="a, b", resource_metadata="{PRM}", Basic realm="other"'],
])
def test_doctor_finds_bearer_metadata_across_challenges(wire, monkeypatch, challenges):
    requests, steps = wire
    steps[0] = httpx.Response(401, headers=[("WWW-Authenticate", value) for value in challenges])
    assert _run(monkeypatch, "doctor", "--remote", URL) == 2
    assert [str(r.url) for r in requests] == [URL, PRM, ISSUER]


@pytest.mark.parametrize("challenge", [
    f'Bearer realm="a", Basic realm="b", resource_metadata="{PRM}"',
    f'Bearer realm="a, resource_metadata=\\"{PRM}\\""',
    f'Bearer resource_metadata="{PRM}", resource_metadata="{PRM}"',
    f'Bearer resource_metadata="{PRM}", Bearer resource_metadata="{PRM}/"',
])
def test_doctor_ignores_non_bearer_parameters_and_rejects_ambiguous_metadata(wire, monkeypatch, challenge):
    requests, steps = wire
    steps[0] = httpx.Response(401, headers={"WWW-Authenticate": challenge})
    assert _run(monkeypatch, "doctor", "--remote", URL, "--with-token") == 1
    assert len(requests) == 1
    assert sys.stdin.tell() == 0


def test_doctor_reports_undecodable_token_in_json(wire, monkeypatch, capsys):
    monkeypatch.setattr(sys, "stdin", _undecodable_token())
    assert _run(monkeypatch, "doctor", "--remote", URL, "--with-token", "--json") == 1
    out = capsys.readouterr()
    report = json.loads(out.out)
    assert report["status"] == "failed" and report["stage"] == "authenticated initialize"
    assert "token" in report["detail"] and TOKEN not in out.out and not out.err
    assert len(wire[0]) == 3  # Discovery only.


@pytest.mark.parametrize("where", ["network", "prompt"])
def test_interrupted_doctor_reports_stage_in_json(wire, monkeypatch, capsys, where):
    requests, steps = wire
    if where == "network":
        steps[0] = KeyboardInterrupt()
    else:
        def interrupt(_prompt):
            raise KeyboardInterrupt

        monkeypatch.setattr(remote, "_secret", interrupt)
    assert _run(monkeypatch, "doctor", "--remote", URL, "--with-token", "--json") == 1
    out = capsys.readouterr()
    report = json.loads(out.out)
    assert report["status"] == "failed" and "interrupted" in report["detail"].lower()
    assert report["stage"] == ("TLS and OAuth challenge" if where == "network" else "authenticated initialize")
    assert len(requests) == (1 if where == "network" else 3)
    assert not out.err and ".env" not in out.out and TOKEN not in out.out


@pytest.mark.parametrize(("pasted", "advertised"), [("/mcp", "/mcp/"), ("/mcp/", "/mcp")])
def test_doctor_explains_real_metadata_slash_mismatch(wire, monkeypatch, capsys, pasted, advertised):
    requests, steps = wire
    pointer = ORIGIN + "/.well-known/oauth-protected-resource" + advertised
    steps[0] = httpx.Response(401, headers={"WWW-Authenticate": f'Bearer resource_metadata="{pointer}"'})
    steps[1] = httpx.Response(200, json={"resource": ORIGIN + advertised, "authorization_servers": [ORIGIN]})
    assert _run(monkeypatch, "doctor", "--remote", ORIGIN + pasted, "--with-token") == 1
    assert "trailing slash" in capsys.readouterr().out
    assert [str(r.url) for r in requests] == [ORIGIN + pasted, pointer]
    assert sys.stdin.tell() == 0


@pytest.mark.parametrize("sse", [False, True])
def test_credential_only_sent_to_exact_endpoint_after_discovery(wire, monkeypatch, capsys, sse):
    requests, steps = wire
    if sse:
        def stream():
            yield b": keep-alive\r\n\r\ndata: "
            yield json.dumps(REPLY).encode() + b"\r\n"
            yield b"\r\n"
            pytest.fail("doctor read past the completed initialize event")

        steps[3] = httpx.Response(200, content=stream(), headers={"content-type": "text/event-stream"})
    assert _run(monkeypatch, "doctor", "--remote=" + URL, "--with-token") == 0
    assert [str(r.url) for r in requests] == [URL, PRM, ISSUER, URL]
    assert requests[-1].headers["Authorization"] == "Bearer " + TOKEN
    assert json.loads(requests[-1].content)["method"] == "initialize"
    out = capsys.readouterr()
    assert "PASS  authenticated initialize" in out.out
    assert TOKEN not in out.out + out.err


@pytest.mark.parametrize("url", [
    "http://gov.example.org/mcp", "https://localhost/mcp", "https://127.0.0.1/mcp",
    "https://gov.example.org:8443/mcp", URL + "?key=" + TOKEN, URL + "#fragment",
    "https://user:" + TOKEN + "@gov.example.org/mcp",
])
def test_bad_endpoints_rejected_before_contact(wire, monkeypatch, capsys, url):
    assert _run(monkeypatch, "doctor", "--remote", url) == 1
    assert wire[0] == []
    out = capsys.readouterr()
    assert TOKEN not in out.out + out.err


@pytest.mark.parametrize(("step", "bad", "text"), [
    (0, httpx.ConnectError(TOKEN), "TLS"),
    (0, httpx.Response(307, headers={"Location": URL + "/"}), "redirect"),
    (0, httpx.Response(401), "resource_metadata"),
    (0, httpx.Response(401, headers={"www-authenticate":
        'Bearer resource_metadata="https://other.example/inspect"'}), "origin"),
    (0, httpx.Response(403), "Origin"),
    (0, httpx.Response(200), "protected endpoint"),
    (1, httpx.Response(401), "public"),
    (2, httpx.Response(401), "public"),
    (1, httpx.Response(200, json={"resource": URL + "/"}), "trailing slash"),
    (1, httpx.Response(200, json={"resource": URL, "authorization_servers": ["https://other.example"]}), "issuer"),
    (1, httpx.Response(200, text=TOKEN), "HTML"),
    (1, httpx.Response(200, json={"resource": "x" * 140000}), "128 KiB"),
    (2, httpx.Response(200, json={"issuer": ORIGIN, "code_challenge_methods_supported": ["plain"]}), "S256"),
    (3, httpx.Response(421), "ALLOWED_HOSTS"),
    (3, httpx.Response(401), "rejected"),
    (3, httpx.Response(200, json={"error": {"message": TOKEN}}), "initialize"),
    (3, httpx.Response(200, json={**REPLY, "id": "other"}), "initialize"),
    (3, httpx.Response(200, json={**REPLY, "result": {**REPLY["result"], "protocolVersion": "unknown"}}), "initialize"),
    (3, httpx.Response(200, json={**REPLY, "result": {**REPLY["result"], "serverInfo": {"name": "mcp"}}}), "initialize"),
])
def test_diagnostic_stops_at_failure_without_echoing_input(wire, monkeypatch, capsys, step, bad, text):
    requests, steps = wire
    steps[step] = bad
    assert _run(monkeypatch, "doctor", "--remote", URL, "--with-token", "--json") == 1
    out = capsys.readouterr()
    assert TOKEN not in out.out + out.err
    report = json.loads(out.out)
    assert report["status"] == "failed" and text in report["detail"]
    assert len(requests) == step + 1
    if step < 3:
        assert sys.stdin.tell() == 0


@pytest.fixture
def checkout(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for key in list(os.environ):
        if key.startswith(("UNITARES_", "COMPOSE_", "POSTGRES_", "LEASE_PLANE_", "CLOUDFLARE_", "REDIS_")):
            monkeypatch.delenv(key)
    for name in ("docker-compose.yml", "docker-compose.cloud.yml"):
        shutil.copyfile(ROOT / name, tmp_path / name)
    monkeypatch.setattr(sys, "stdin", io.StringIO(TOKEN + "\n"))
    return tmp_path / ".env"


def test_shell_launcher_remote_commands(checkout, monkeypatch):
    # A symlinked install must run its own code while preparing the caller's checkout.
    launcher = checkout.parent / "installed unitares"
    launcher.symlink_to(ROOT / "scripts/unitares")
    # All remote commands load argparse, including previews without HTTP dependencies.
    (checkout.parent / "argparse.py").write_text("raise RuntimeError('shadowed argparse')")
    monkeypatch.setenv("PYTHONPATH", str(checkout.parent))
    # Remote dispatch must happen even before expanding HOME for the session cache.
    monkeypatch.delenv("HOME", raising=False)

    def run(*argv):
        result = subprocess.run(
            [launcher, *argv], text=True, capture_output=True, input=TOKEN + "\n", timeout=10,
        )
        assert TOKEN not in result.stdout + result.stderr
        return result

    preview = run("connect", "--remote=" + HOST)
    assert preview.returncode == 0 and URL in preview.stdout
    assert not checkout.exists()
    assert run("connect", "--remote", HOST, "--apply").returncode == 0
    assert dotenv_values(checkout)["CLOUDFLARE_TUNNEL_TOKEN"] == TOKEN
    failure = run("doctor", "--remote", "http://invalid", "--json")
    assert failure.returncode == 1 and json.loads(failure.stdout)["status"] == "failed"
    assert run("doctor", "--with-token").returncode == 2
    assert "--remote" in run("doctor", "--help").stdout


@pytest.mark.parametrize("brew", [False, True])
def test_shell_launcher_uses_packaged_python_and_can_prepare_without_httpx(tmp_path, brew):
    root = tmp_path / ("libexec/app" if brew else "checkout")
    interpreter = (root.parent / "venv" if brew else root / ".venv") / "bin/python"
    interpreter.parent.mkdir(parents=True)
    # Disable site-packages to reproduce a fresh host with only the standard library.
    interpreter.write_text('#!/bin/sh\nexec python3 -S "$@"\n')
    interpreter.chmod(0o755)
    for name in ("scripts/unitares", "unitares/remote.py"):
        (root / name).parent.mkdir(parents=True)
        shutil.copy(ROOT / name, root / name)
    launcher = root / "scripts/unitares"
    preview = subprocess.run([launcher, "connect", "--remote", HOST], text=True, capture_output=True)
    assert preview.returncode == 0 and URL in preview.stdout
    result = subprocess.run(
        [launcher, "doctor", "--remote", URL, "--json"], text=True, capture_output=True, timeout=5,
    )
    assert result.returncode == 1 and "require httpx" in json.loads(result.stdout)["detail"]
    assert not result.stderr


def test_setup_is_preview_by_default_and_does_not_take_over_an_existing_install(checkout, monkeypatch):
    assert _run(monkeypatch, "connect", "--remote", HOST) == 0
    assert not checkout.exists()
    checkout.write_text("old")
    assert _run(monkeypatch, "connect", "--remote", HOST, "--apply") == 1
    assert checkout.read_text() == "old"
    checkout.unlink()
    checkout.symlink_to(checkout.parent / "missing")
    assert _run(monkeypatch, "connect", "--remote", HOST, "--apply") == 1
    assert not checkout.exists()
    assert sys.stdin.tell() == 0


def test_remote_apply_cannot_be_abbreviated(checkout, monkeypatch):
    with pytest.raises(SystemExit) as exc:
        _run(monkeypatch, "connect", "--remote", HOST, "--a")
    assert exc.value.code == 2
    assert not checkout.exists()
    assert sys.stdin.tell() == 0


def test_remote_token_flag_cannot_be_abbreviated(wire, monkeypatch):
    with pytest.raises(SystemExit) as exc:
        _run(monkeypatch, "doctor", "--remote", URL, "--with")
    assert exc.value.code == 2
    assert not wire[0]
    assert sys.stdin.tell() == 0


@pytest.mark.parametrize("key", [
    "UNITARES_HTTP_API_TOKEN", "UNITARES_HTTP_AGENT_TOKENS", "UNITARES_OAUTH_STATIC_CLIENT_ID",
    "UNITARES_OAUTH_STATIC_CLIENT_SECRET", "UNITARES_OAUTH_STATIC_REDIRECT_URIS",
    "UNITARES_READ_ONLY_TOKENS", "UNITARES_HUB_TOKEN", "UNITARES_TRUSTED_NETWORKS",
])
def test_setup_rejects_inherited_compose_credentials(checkout, monkeypatch, capsys, key):
    monkeypatch.setenv(key, "ambient-must-stay-local")
    assert _run(monkeypatch, "connect", "--remote", HOST, "--apply") == 1
    captured = capsys.readouterr()
    assert key in captured.err
    assert "ambient-must-stay-local" not in captured.err + captured.out
    assert not checkout.exists()
    assert sys.stdin.tell() == 0


def test_setup_rejects_bad_host_overrides_and_invalid_token(checkout, monkeypatch):
    args = ["connect", "--remote", HOST, "--apply"]
    assert _run(monkeypatch, "connect", "--remote", HOST + "\nBAD=value", "--apply") == 1
    monkeypatch.setenv("UNITARES_OAUTH_AUTO_APPROVE", "true")
    assert _run(monkeypatch, *args) == 1
    monkeypatch.delenv("UNITARES_OAUTH_AUTO_APPROVE")
    monkeypatch.setattr(sys, "stdin", io.StringIO("bad'input"))
    assert _run(monkeypatch, *args) == 1
    assert not checkout.exists()


def test_setup_rejects_undecodable_token_without_writing_env(checkout, monkeypatch, capsys):
    monkeypatch.setattr(sys, "stdin", _undecodable_token())
    assert _run(monkeypatch, "connect", "--remote", HOST, "--apply") == 1
    out = capsys.readouterr()
    assert "token" in out.err and "Traceback" not in out.err
    assert TOKEN not in out.err + out.out
    assert not checkout.exists()


def test_fresh_config_has_private_secrets_and_one_canonical_url(checkout, monkeypatch, capsys):
    assert _run(monkeypatch, "connect", "--remote", HOST, "--apply") == 0
    assert stat.S_IMODE(checkout.stat().st_mode) == 0o600
    settings = dotenv_values(checkout)
    assert settings["UNITARES_OAUTH_ISSUER_URL"] == settings["UNITARES_DASHBOARD_ORIGIN"] == ORIGIN
    assert settings["UNITARES_OAUTH_RESOURCE_URL"] == URL
    assert settings["UNITARES_OAUTH_REQUIRED"] == settings["UNITARES_REST_STRICT"] == "1"
    assert settings["UNITARES_OAUTH_AUTO_APPROVE"] == settings["UNITARES_OAUTH_DYNAMIC_REGISTRATION"] == "false"
    assert settings["UNITARES_MCP_BEARER_TOKEN"] == settings["UNITARES_MCP_BEARER_TOKENS"]
    assert settings["CLOUDFLARE_TUNNEL_TOKEN"] == TOKEN
    assert len(base64.urlsafe_b64decode(settings["UNITARES_LEASE_ATTESTATION_SIGNING_KEY"] + "=")) == 32
    out = capsys.readouterr()
    private = [settings[key] for key in ("UNITARES_OPERATOR_TOKENS", "UNITARES_MCP_BEARER_TOKEN",
        "UNITARES_OAUTH_SECRET", "POSTGRES_PASSWORD", "LEASE_PLANE_BEARER_TOKEN")]
    assert len(set(private)) == len(private)
    assert all(value and value not in out.out + out.err for value in [TOKEN, *private])


@pytest.mark.skipif(not shutil.which("docker"), reason="Docker CLI unavailable")
def test_generated_configuration_renders_real_compose_stack(checkout, monkeypatch):
    if subprocess.run(["docker", "compose", "version"], capture_output=True).returncode:
        pytest.skip("Docker Compose unavailable")
    assert _run(monkeypatch, "connect", "--remote", HOST, "--apply") == 0
    result = subprocess.run(["docker", "compose", "config", "--format", "json"], capture_output=True)
    assert result.returncode == 0
    services = json.loads(result.stdout)["services"]
    assert services["cloudflared"]["network_mode"] == "service:governance-mcp"
    mcp = services["governance-mcp"]["environment"]
    lease = services["lease-plane"]["environment"]
    assert mcp["UNITARES_OAUTH_PUBLIC_PORT"] == "8772"
    assert mcp["UNITARES_OAUTH_RESOURCE_URL"] == URL
    assert json.loads(lease["UNITARES_LEASE_TRUSTED_ISSUERS"]) == {
        mcp["UNITARES_LEASE_ATTESTATION_ISSUER"]: "http://governance-mcp:8767/v1/lease-holder/keys",
    }
    assert lease["UNITARES_MCP_BEARER_TOKEN"] == mcp["UNITARES_MCP_BEARER_TOKENS"]
