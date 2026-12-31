"""Setup and diagnostics for a single-host UNITARES cloud deployment."""

from __future__ import annotations

import argparse
import getpass
import json
import os
from pathlib import Path
import re
import secrets
import sys
import tempfile
import time
from typing import TYPE_CHECKING
from urllib.request import parse_http_list
import warnings

if TYPE_CHECKING:
    import httpx


class RemoteError(Exception):
    """A safe diagnostic, never a remote body, credential or raw exception."""


_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
_HOST = re.compile(rf"(?:{_LABEL}\.)+[a-z](?:[a-z0-9-]{{0,61}}[a-z0-9])?")
_INIT = {
    "jsonrpc": "2.0", "id": "doctor", "method": "initialize",
    "params": {"protocolVersion": "2025-06-18", "capabilities": {},
               "clientInfo": {"name": "unitares-doctor", "version": "1"}},
}


def _secret(prompt: str) -> str:
    try:
        if not sys.stdin.isatty():
            value = sys.stdin.readline().rstrip("\r\n")
        else:
            with warnings.catch_warnings():
                warnings.simplefilter("error", getpass.GetPassWarning)
                value = getpass.getpass(prompt)
    except UnicodeError:
        raise RemoteError("Could not decode the token. Supply the token as plain ASCII text.") from None
    if not re.fullmatch(r"[A-Za-z0-9._~+/-]+=*", value):
        raise RemoteError("A non-empty token is required. Supply just the token, without a prefix.")
    return value


def _origin(host: str) -> str:
    if len(host) > 253 or not _HOST.fullmatch(host) or host.endswith((".local", ".localhost")):
        raise RemoteError("Use a lowercase public DNS hostname such as gov.example.org.")
    return "https://" + host


def _connect(host: str, apply: bool, *, caddy: bool = False) -> int:
    origin = _origin(host)
    endpoint = origin + "/mcp"
    if caddy:
        print(f"Fresh Caddy deployment for {endpoint}")
        print(f"Point {host} directly at this host's public IPv4 address with an A record only.")
        print("Allow inbound TCP ports 80 and 443.")
    else:
        print(f"Fresh Cloudflare Tunnel deployment for {endpoint}")
        print(f"Route {host} to http://127.0.0.1:8772 with a final http_status:404 rule.")
    if not apply:
        print("Preview only. From a fresh UNITARES Compose checkout with empty volumes, run")
        print(f"  unitares connect --remote {host}{' --caddy' if caddy else ''} --apply")
        if not caddy:
            print("This asks for the tunnel token and creates a private .env without starting services.")
        else:
            print("This creates a private .env without starting services.")
        return 0

    files = ("docker-compose.yml", "docker-compose.cloud.yml")
    if caddy:
        files += ("docker-compose.caddy.yml",)
    if not all(Path(name).is_file() for name in files):
        raise RemoteError("Run from a fresh UNITARES checkout containing all required Compose files.")
    if os.path.lexists(".env"):
        raise RemoteError("Refusing to overwrite .env. Follow the cloud deploy runbook for an existing stack.")
    bearer = secrets.token_hex(32)
    issuer = "unitares-" + secrets.token_hex(12)
    settings = {
        "COMPOSE_FILE": ":".join(files),
        "POSTGRES_PASSWORD": secrets.token_hex(32),
        "LEASE_PLANE_BEARER_TOKEN": secrets.token_hex(32),
        "UNITARES_LEASE_ATTESTATION_SIGNING_KEY": secrets.token_urlsafe(32),
        "UNITARES_LEASE_ATTESTATION_ISSUER": issuer,
        "UNITARES_LEASE_ATTESTATION_AUDIENCE": issuer + "-lease-plane",
        "UNITARES_LEASE_TRUSTED_ISSUERS": json.dumps(
            {issuer: "http://governance-mcp:8767/v1/lease-holder/keys"}, separators=(",", ":"),
        ),
        "UNITARES_MCP_BEARER_TOKEN": bearer,
        "UNITARES_MCP_BEARER_TOKENS": bearer,
        "UNITARES_OPERATOR_TOKENS": secrets.token_hex(32),
        "UNITARES_REST_STRICT": "1",
        "UNITARES_MCP_ALLOWED_HOSTS": f"localhost,127.0.0.1,{host},{host}:*",
        "UNITARES_MCP_ALLOWED_ORIGINS": origin,
        "UNITARES_HTTP_CORS_EXTRA_ORIGINS": origin,
        "UNITARES_DASHBOARD_RP_ID": host,
        "UNITARES_DASHBOARD_ORIGIN": origin,
        "UNITARES_OAUTH_ISSUER_URL": origin,
        "UNITARES_OAUTH_RESOURCE_URL": endpoint,
        "UNITARES_OAUTH_SECRET": secrets.token_hex(32),
        "UNITARES_OAUTH_REQUIRED": "1",
        "UNITARES_OAUTH_DYNAMIC_REGISTRATION": "false",
        "UNITARES_OAUTH_AUTO_APPROVE": "false",
    }
    # Compose gives shell variables precedence over .env. Include inputs
    # we leave unset, such as static OAuth clients and REST credentials.
    inputs = settings.keys() | {
        "CLOUDFLARE_TUNNEL_TOKEN", "COMPOSE_DISABLE_ENV_FILE", "COMPOSE_ENV_FILES",
        "COMPOSE_PATH_SEPARATOR", "COMPOSE_PROFILES",
    }
    for name in files:
        inputs.update(re.findall(r"\$\{([A-Z_][A-Z_0-9]*)", Path(name).read_text(encoding="utf-8")))
    overrides = inputs & os.environ.keys()
    if overrides:
        raise RemoteError("Unset exported Compose overrides first, including " + ", ".join(sorted(overrides)))
    if not caddy:
        settings["COMPOSE_PROFILES"] = "cloudflare"
        settings["UNITARES_OAUTH_PUBLIC_PORT"] = "8772"
        settings["CLOUDFLARE_TUNNEL_TOKEN"] = _secret("Cloudflare tunnel token: ")
    # Publish only the complete file. A hard link refuses even a dangling
    # destination symlink or a competing installer that won the race.
    with tempfile.NamedTemporaryFile(mode="w", dir=".", suffix=".tmp") as stream:
        for key, value in settings.items():
            stream.write(f"{key}='{value}'\n")
        stream.flush()
        os.link(stream.name, ".env")
    print("Created .env. Back it up privately. Start and check the stack with")
    print("  docker compose up -d --wait --build")
    print(f"  unitares doctor --remote {endpoint}")
    print("Follow 'Bootstrap the first dashboard passkey' in docs/operations/cloud-deploy-runbook.md.")
    print(f"Mint an enrollment code with the operator token, enroll a passkey at {origin}/auth/signin?enroll=1,")
    print(f"then sign in at {origin}/dashboard to create connector credentials.")
    return 0


def _status(response: httpx.Response, expected: int, *, authenticated: bool = False) -> None:
    status = response.status_code
    if status == expected:
        return
    if 300 <= status < 400:
        hint = "Use the exact public URL and remove proxy redirects."
    elif status == 421:
        hint = "Check UNITARES_MCP_ALLOWED_HOSTS and the forwarded Host."
    elif status == 403:
        hint = "Check the Origin allowlist and edge access or bot challenges."
    elif status == 401 and not authenticated:
        hint = "OAuth discovery must be public. Check edge and server access rules for /.well-known/*."
    elif status == 401:
        hint = "The credential was rejected. Sign in again."
    elif status == 503:
        hint = "Check OAuth startup and the connector store."
    elif expected == 401:
        hint = "Expected a protected endpoint. Check the tunnel target and OAuth gate."
    else:
        hint = "Check the public tunnel and server logs."
    raise RemoteError(f"HTTP {status}. {hint}")


def _metadata_url(headers: httpx.Headers) -> str:
    """Find one metadata URL among Bearer challenges (RFC 9110 §11.6.1)."""
    # HTTPX joins repeated headers with commas. Split outside quoted strings
    # only. A name=value item continues the preceding challenge.
    bearer = False
    pointers = []
    for item in parse_http_list(headers.get("www-authenticate", "")):
        if not item:
            continue
        if not re.match(r"[^= \t]+[ \t]*=", item):
            scheme, _, item = item.partition(" ")
            bearer = scheme.lower() == "bearer"
        name, _, value = item.partition("=")
        if bearer and name.strip().lower() == "resource_metadata":
            pointers.append(value.strip())
    if len(pointers) != 1 or not (match := re.fullmatch(r'"([^"]+)"', pointers[0])):
        raise RemoteError("Expected a Bearer challenge with a single resource_metadata URL.")
    return match[1]


def _parse(body: bytes) -> dict:
    try:
        data = json.loads(body)
    except (ValueError, RecursionError):
        data = None
    if not isinstance(data, dict):
        raise RemoteError("Expected JSON. Check for an HTML login or edge challenge.")
    return data


def _document(response: httpx.Response, *, initialize: bool = False) -> dict:
    """Bound discovery documents and stop at the first initialize response."""
    _status(response, 200, authenticated=initialize)
    media = response.headers.get("content-type", "").split(";")[0].strip().lower()
    event_stream = initialize and media == "text/event-stream"
    if not event_stream and media != "application/json":
        raise RemoteError("Expected JSON. Check for an HTML login or edge challenge.")
    body = bytearray()
    received = 0
    deadline = time.monotonic() + 12
    for chunk in response.iter_bytes():
        received += len(chunk)
        if received > 131072:
            raise RemoteError("Response exceeded 128 KiB.")
        if time.monotonic() > deadline:
            raise RemoteError("Timed out waiting for a complete response.")
        body.extend(chunk)
        if event_stream:
            while boundary := re.search(rb"\r?\n\r?\n", body):
                lines = body[:boundary.start()].splitlines()
                del body[:boundary.end()]
                payload = b"\n".join(line[5:].lstrip() for line in lines if line.startswith(b"data:"))
                if payload:
                    message = _parse(payload)
                    if "id" in message:
                        return message
    if event_stream:
        raise RemoteError("Stream ended before the initialize response.")
    return _parse(bytes(body))


def _doctor(url: str, with_token: bool, as_json: bool) -> int:
    checks = []
    stage = "endpoint"
    status = "failed"
    try:
        match = re.fullmatch(r"https://([^/]+)/mcp/?", url)
        if not match:
            raise RemoteError("Use the exact HTTPS endpoint on port 443, e.g. https://gov.example.org/mcp.")
        origin = _origin(match[1])
        try:
            import httpx
        except ImportError:
            raise RemoteError(
                "Remote diagnostics require httpx. Install the UNITARES package dependencies "
                "in the launcher's Python environment."
            ) from None
        stage = "TLS and OAuth challenge"
        headers = {"Accept": "application/json, text/event-stream"}
        with httpx.Client(timeout=8, trust_env=False, follow_redirects=False,
                          headers={"Accept-Encoding": "identity"}) as client:
            with client.stream("POST", url, json=_INIT, headers=headers) as response:
                _status(response, 401)
                pointer = _metadata_url(response.headers)
            checks.append(stage)
            stage = "protected resource metadata"
            well_known = origin + "/.well-known/oauth-protected-resource"
            # Both routes reach the same server. Fetch its advertised
            # metadata before diagnosing an exact resource spelling mismatch.
            if pointer not in (well_known, well_known + "/mcp", well_known + "/mcp/"):
                raise RemoteError("Expected the advertised metadata URL on this HTTPS origin.")
            with client.stream("GET", pointer) as response:
                metadata = _document(response)
            if metadata.get("resource") != url:
                raise RemoteError("Resource differs from the pasted URL. Check UNITARES_OAUTH_RESOURCE_URL and trailing slash.")
            if metadata.get("authorization_servers") not in ([origin], [origin + "/"]):
                raise RemoteError("Expected the built-in issuer on the same origin.")
            checks.append(stage)
            stage = "OAuth issuer and PKCE"
            with client.stream("GET", origin + "/.well-known/oauth-authorization-server") as response:
                auth = _document(response)
            methods = auth.get("code_challenge_methods_supported")
            if (auth.get("issuer") != metadata["authorization_servers"][0]
                    or auth.get("authorization_endpoint") != origin + "/authorize"
                    or auth.get("token_endpoint") != origin + "/token"
                    or not isinstance(methods, list) or "S256" not in methods):
                raise RemoteError("Check the issuer, authorization and token URLs and PKCE S256 support.")
            checks.append(stage)
            stage = "authenticated initialize"
            if with_token:
                headers["Authorization"] = "Bearer " + _secret("MCP access token: ")
                with client.stream("POST", url, json=_INIT, headers=headers) as response:
                    message = _document(response, initialize=True)
                result = message.get("result")
                if (message.get("jsonrpc") != "2.0" or message.get("id") != _INIT["id"]
                        or "error" in message or not isinstance(result, dict)
                        or not isinstance(result.get("serverInfo"), dict)
                        or not all(isinstance(result["serverInfo"].get(key), str)
                                   and result["serverInfo"][key].strip() for key in ("name", "version"))
                        or not isinstance(result.get("capabilities"), dict)
                        or result.get("protocolVersion") != _INIT["params"]["protocolVersion"]):
                    raise RemoteError("Expected a successful MCP initialize result.")
                checks.append(stage)
                status, detail = "ok", "MCP initialization succeeded."
            else:
                status, detail = "partial", "Discovery passed. Run again with --with-token to verify initialize."
    except RemoteError as exc:
        detail = str(exc)
    except KeyboardInterrupt:
        status, detail = "failed", "Remote check interrupted."
    except (EOFError, getpass.GetPassWarning):
        detail = "Could not read a token privately."
    except (httpx.HTTPError, OSError):
        detail = "Connection failed. Check DNS, TLS certificate, tunnel and port 443."
    if as_json:
        print(json.dumps({"status": status, "checks_passed": checks, "stage": stage, "detail": detail}))
    else:
        for check in checks:
            print(f"PASS  {check}")
        print(f"{status.upper()}  {stage} — {detail}" if status != "ok" else detail)
    return {"ok": 0, "failed": 1, "partial": 2}[status]


def remote_main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="unitares", allow_abbrev=False)
    commands = parser.add_subparsers(dest="command", required=True)
    connect = commands.add_parser("connect", allow_abbrev=False, help="Prepare a fresh remote Compose deployment.")
    connect.add_argument("--remote", required=True, metavar="HOST")
    connect.add_argument("--caddy", action="store_true", help="Use Caddy for automatic HTTPS instead of Cloudflare Tunnel.")
    connect.add_argument("--apply", action="store_true", help="Create a new .env in this checkout.")
    doctor = commands.add_parser("doctor", allow_abbrev=False, help="Verify a public UNITARES OAuth endpoint.")
    doctor.add_argument("--remote", required=True, metavar="HTTPS_MCP_URL")
    doctor.add_argument("--with-token", action="store_true", help="Read a token privately or from stdin after discovery.")
    doctor.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    if args.command == "doctor":
        return _doctor(args.remote, args.with_token, args.json)
    try:
        return _connect(args.remote, args.apply, caddy=args.caddy)
    except RemoteError as exc:
        print(f"unitares: {exc}", file=sys.stderr)
    except (EOFError, OSError, getpass.GetPassWarning, KeyboardInterrupt):
        print("unitares: could not read input or create the private .env.", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(remote_main(sys.argv[1:]))
