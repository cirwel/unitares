"""Run the Azure bootstrap's CLI step and resolve the actual Compose overlays offline."""

import ipaddress
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
from urllib.parse import quote

from dotenv import dotenv_values
import pytest
import yaml

from unitares import cli

ROOT = Path(__file__).resolve().parents[1]
TEMPLATE = "deploy/azure/azuredeploy.json"
HOST = "unitares-example.westus.cloudapp.azure.com"
ORIGIN = "https://" + HOST


def test_only_one_explicit_private_proxy_can_forward_client_addresses(monkeypatch):
    from src.services.mcp_transport_service import FORWARDED_ALLOW_IPS, _main_forwarded_allow_ips

    monkeypatch.delenv("UNITARES_MCP_PROXY_IP", raising=False)
    assert _main_forwarded_allow_ips() == FORWARDED_ALLOW_IPS
    for bad in ("*", "10.0.0.0/8", "10.0.0.1,10.0.0.2", "localhost", "127.0.0.1", "203.0.113.9", "::1"):
        monkeypatch.setenv("UNITARES_MCP_PROXY_IP", bad)
        with pytest.raises(ValueError, match="UNITARES_MCP_PROXY_IP"):
            _main_forwarded_allow_ips()


@pytest.fixture
def host(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for name in ("docker-compose.yml", "docker-compose.cloud.yml", "docker-compose.caddy.yml"):
        shutil.copy(ROOT / name, name)
    Path("docker").mkdir()
    shutil.copy(ROOT / "docker/Caddyfile", "docker")
    for key in list(os.environ):
        if key.startswith(("UNITARES_", "COMPOSE_", "POSTGRES_", "LEASE_PLANE_", "CLOUDFLARE_", "REDIS_")):
            monkeypatch.delenv(key)
    monkeypatch.setattr(sys, "stdin", None)
    return tmp_path / ".env"


def run(monkeypatch, *args):
    monkeypatch.setattr(sys, "argv", ["unitares", "connect", *args])
    return cli.main()


def test_caddy_preview_and_failures_leave_host_untouched(host, monkeypatch, capsys):
    with pytest.raises(SystemExit):
        run(monkeypatch, "--caddy")
    assert run(monkeypatch, "--remote", HOST, "--caddy") == 0
    preview = capsys.readouterr().out
    assert ORIGIN + "/mcp" in preview and "--caddy --apply" in preview
    assert "IPv4" in preview and "A record only" in preview
    assert "tunnel token" not in preview
    args = ["--remote", HOST, "--caddy", "--apply"]
    assert run(monkeypatch, "--remote", HOST + "/mcp", "--caddy", "--apply") == 1
    for name in ("COMPOSE_PROFILES", "COMPOSE_DISABLE_ENV_FILE", "UNITARES_OAUTH_PUBLIC_PORT"):
        with monkeypatch.context() as env:
            env.setenv(name, "1")
            assert run(env, *args) == 1
    Path("docker-compose.caddy.yml").unlink()
    assert run(monkeypatch, *args) == 1
    assert not host.exists()


def test_template_bootstrap_and_caddy_contract(host, monkeypatch, capsys):
    template = json.loads((ROOT / TEMPLATE).read_text())
    resources = {r["type"].split("/")[-1]: r["properties"] for r in template["resources"]}
    assert set(template["parameters"]) == {"sshPublicKey", "adminIPv4", "vmSize"}
    size = template["parameters"]["vmSize"]
    assert size["defaultValue"] in size["allowedValues"]
    assert resources["virtualMachines"]["hardwareProfile"]["vmSize"] == "[parameters('vmSize')]"
    vm = resources["virtualMachines"]["osProfile"]
    assert vm["linuxConfiguration"]["disablePasswordAuthentication"] is True
    assert "dnsSettings.fqdn" in vm["customData"] and "dnsSettings.fqdn" in template["outputs"]["serverURL"]["value"]
    rules = resources["networkSecurityGroups"]["securityRules"]
    web, ssh, deny = (r["properties"] for r in rules)
    assert web["destinationPortRanges"] == ["80", "443"]
    assert ssh["destinationPortRange"] == "22"
    assert template["variables"]["adminAddress"] == "[trim(parameters('adminIPv4'))]"
    assert ssh["sourceAddressPrefix"] == (
        "[if(endsWith(variables('adminAddress'), '/32'), variables('adminAddress'), "
        "concat(variables('adminAddress'), '/32'))]"
    )
    assert deny["access"] == "Deny" and deny["destinationPortRange"] == "*"
    assert web["priority"] < ssh["priority"] < deny["priority"] < 65000
    boot = "\n".join(template["variables"]["boot"]).replace("@HOST@", HOST)
    subprocess.run(["bash", "-n"], input=boot, text=True, check=True)
    assert "docker compose up -d --build --wait" in boot
    command = next(line for line in boot.splitlines() if line.startswith("python3 -m unitares "))
    args = command.split()[4:]
    assert run(monkeypatch, *args) == 0
    config = dotenv_values(host)
    assert stat.S_IMODE(host.stat().st_mode) == 0o600
    assert "COMPOSE_PROFILES" not in config and "CLOUDFLARE_TUNNEL_TOKEN" not in config
    assert config["UNITARES_DASHBOARD_RP_ID"] == HOST
    assert config["UNITARES_OAUTH_ISSUER_URL"] == config["UNITARES_DASHBOARD_ORIGIN"] == ORIGIN
    assert config["UNITARES_OAUTH_RESOURCE_URL"] == ORIGIN + "/mcp"
    assert config["UNITARES_OAUTH_DYNAMIC_REGISTRATION"] == config["UNITARES_OAUTH_AUTO_APPROVE"] == "false"
    assert run(monkeypatch, *args) == 1
    assert dotenv_values(host) == config
    out = capsys.readouterr()
    for key in ("UNITARES_OPERATOR_TOKENS", "UNITARES_OAUTH_SECRET", "POSTGRES_PASSWORD"):
        assert config[key] and config[key] not in out.out + out.err
    template_url = "https://raw.githubusercontent.com/cirwel/unitares/master/" + TEMPLATE
    assert quote(template_url, safe="") in (ROOT / "docs/operations/cloud-deploy-runbook.md").read_text()


def test_generated_settings_serve_discovery_and_protect_the_main_listener(host, monkeypatch):
    # Startup reads OAuth settings at import time. Keep this server in its own
    # interpreter and exercise the ASGI routes without starting any services.
    assert run(monkeypatch, "--remote", HOST, "--caddy", "--apply") == 0
    script = """
import asyncio
import os
from unittest.mock import patch
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware
from src import dashboard_auth, mcp_server as server
from src.mcp_compat import mcp_httpx
from src.services.mcp_transport_service import McpAuthConfig, build_transport_runtime

async def verify():
    assert server._oauth_provider and not server._oauth_public_port
    with patch("src.background_tasks.start_all_background_tasks"):
        runtime = build_transport_runtime(
            server.mcp, auth_config=McpAuthConfig(
                oauth_provider=server._oauth_provider, auth_settings=server._auth_settings,
                required_scopes=tuple(server._OAUTH_REQUIRED_SCOPES),
            ),
            host="0.0.0.0", port=8767, reload=False, server_ready_fn=lambda: True,
            set_server_ready=lambda: None, server_start_time=0, server_version="test",
            server_build_sha="test",
        )
    httpx = mcp_httpx()
    origin = os.environ["UNITARES_OAUTH_ISSUER_URL"]
    config = runtime.server.config
    assert config.proxy_headers
    seen = []
    async def observe_client(scope, receive, send):
        seen.append(scope["client"][0])
        await runtime.app(scope, receive, send)
    app = ProxyHeadersMiddleware(observe_client, trusted_hosts=config.forwarded_allow_ips)
    proxy = os.environ["UNITARES_MCP_PROXY_IP"]
    transport = httpx.ASGITransport(app=app, client=(proxy, 12345))
    async with runtime.session_manager.run(), httpx.AsyncClient(
        transport=transport, base_url=origin, follow_redirects=False,
    ) as client:
        for base in ("http://127.0.0.1:8767", origin):
            assert (await client.get(base + "/.well-known/oauth-authorization-server")).status_code == 200
            response = await client.post(base + "/mcp")
            assert response.status_code == 401
            assert origin + "/.well-known/oauth-protected-resource/mcp" in response.headers["www-authenticate"]
        metadata = await client.get("/.well-known/oauth-protected-resource/mcp")
        assert metadata.json()["resource"] == origin + "/mcp"
        for ip in ("192.0.2.1", "192.0.2.2"):
            client.headers["X-Forwarded-For"] = ip
            assert (await client.post("/auth/enroll")).status_code == 403
            assert seen[-1] == ip
            with patch.object(dashboard_auth, "_active_credential_count", return_value=0):
                assert (await client.post("/auth/webauthn/options")).status_code == 409
            assert len(dashboard_auth._options_rate_buckets[ip]) == 1
        assert (await client.post("/v1/tools/call", json={})).status_code in (401, 403)
        other = "172.30.254.4"
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app, client=(other, 12345)),
                                     base_url=origin) as direct:
            await direct.post("/auth/enroll", headers={"X-Forwarded-For": "192.0.2.3"})
            assert seen[-1] == other

asyncio.run(verify())
"""
    services = yaml.safe_load(Path("docker-compose.caddy.yml").read_text())["services"]
    proxy = services["governance-mcp"]["environment"]["UNITARES_MCP_PROXY_IP"]
    subprocess.run([sys.executable, "-c", script], cwd=ROOT, check=True, timeout=90,
                   env={**os.environ, **dotenv_values(host), "UNITARES_MCP_PROXY_IP": proxy})


def test_compose_keeps_oauth_on_the_private_main_listener(host, monkeypatch):
    if not shutil.which("docker") or subprocess.run(["docker", "compose", "version"], capture_output=True).returncode:
        pytest.skip("Docker Compose unavailable")
    assert run(monkeypatch, "--remote", HOST, "--caddy", "--apply") == 0
    resolved = subprocess.run(["docker", "compose", "config", "--format", "json"], capture_output=True, check=True)
    services = json.loads(resolved.stdout)["services"]
    assert "cloudflared" not in services
    proxy = services["caddy"]
    assert proxy["environment"] == {"PUBLIC_HOST": HOST}
    assert any(m["target"] == "/data" and m["type"] == "volume" for m in proxy["volumes"])
    assert "network_mode" not in proxy
    assert set(proxy["networks"]) == {"ingress"}
    app = services["governance-mcp"]
    assert set(app["networks"]) == {"ingress", "default"}
    subnet = ipaddress.ip_network(json.loads(resolved.stdout)["networks"]["ingress"]["ipam"]["config"][0]["subnet"])
    peer = proxy["networks"]["ingress"]["ipv4_address"]
    assert ipaddress.ip_address(peer) in subnet
    assert peer == app["environment"]["UNITARES_MCP_PROXY_IP"]
    assert peer != app["networks"]["ingress"]["ipv4_address"]
    public = {(name, p.get("host_ip"), p["published"]) for name, service in services.items()
              for p in service.get("ports", []) if p.get("host_ip") != "127.0.0.1"}
    assert public == {("caddy", "0.0.0.0", "80"), ("caddy", "0.0.0.0", "443")}
    mcp = services["governance-mcp"]["environment"]
    assert mcp["UNITARES_OAUTH_PUBLIC_PORT"] == ""
    assert mcp["UNITARES_OAUTH_REQUIRED"] == mcp["UNITARES_REST_STRICT"] == "1"
    assert mcp["UNITARES_OAUTH_RESOURCE_URL"] == ORIGIN + "/mcp"
    check = services["governance-mcp"]["healthcheck"]["test"][1]
    assert "/health/ready" in check and "/.well-known/oauth-authorization-server" in check
    assert "8767/mcp" in check and "= 401" in check
    assert proxy["depends_on"]["governance-mcp"]["condition"] == "service_healthy"
    assert "reverse_proxy governance-mcp:8767" in (ROOT / "docker/Caddyfile").read_text()
