"""Regression tests for scripts/unitares — the bash CLI wrapper.

The script is a thin REST client for the governance MCP server, so these tests
require a live server. We start a sacrificial mcp_server.py instance against
the governance_test database on a random port — never the production server
on 8767. Skips if governance_test is not provisioned (see tests/test_db_utils).

What we verify:
    * URL sanitization strips trailing "/mcp" and "/" so a stale
      UNITARES_URL with the streamable-http path still hits the REST API.
    * Clear error reporting on unreachable hosts (no Python traceback leaks).
    * The end-to-end happy path: diag → health → tools → onboard → metrics →
      update, all against a sacrificial agent name and temp session file.
    * Session file persistence of uuid + client_session_id + continuity_token.
"""

from __future__ import annotations

import asyncio
import json
import os
import socket
import stat
import subprocess
import sys
import time
import urllib.request
import uuid
from pathlib import Path

import pytest

from tests.test_db_utils import (
    TEST_DB_URL,
    can_connect_to_test_db,
    ensure_test_database_schema,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
CLI = REPO_ROOT / "scripts" / "unitares"


def _unique_agent_name() -> str:
    """Give each test a fresh identity so repeat runs don't collide with
    the server's trajectory-verification guard on resume."""
    return f"cli-pytest-{int(time.time() * 1000)}-{uuid.uuid4().hex[:8]}"


def _pick_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _wait_for_ready(url: str, timeout_s: float = 60.0) -> None:
    """Wait until /health returns 200. The CLI uses /health (deep check that
    includes DB probe completion), so /health/live is not sufficient — the
    background probe must have run at least once."""
    deadline = time.time() + timeout_s
    last_err: Exception | None = None
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(f"{url}/health", timeout=3) as resp:
                if resp.status == 200:
                    return
                last_err = RuntimeError(f"/health returned {resp.status}")
        except Exception as e:
            last_err = e
        time.sleep(0.5)
    raise TimeoutError(f"mcp_server at {url} not ready after {timeout_s}s: {last_err}")


_TEST_OPERATOR_TOKEN = "pytest-operator-token"


@pytest.fixture(scope="session")
def mcp_test_server(tmp_path_factory):
    """Start a sacrificial mcp_server.py against governance_test on a random
    port. Tears it down after the test session.

    Skips the whole module if governance_test is not reachable — we will not
    fall back to the production server on 8767.
    """
    if not can_connect_to_test_db():
        pytest.skip(
            "governance_test database not available — see db/postgres/README.md "
            "for setup (createdb governance_test + init-extensions.sql)"
        )

    asyncio.run(ensure_test_database_schema())

    port = _pick_free_port()
    url = f"http://127.0.0.1:{port}"
    state_dir = tmp_path_factory.mktemp("cli-server-state")

    env = os.environ.copy()
    env["DB_POSTGRES_URL"] = TEST_DB_URL
    env["UNITARES_MCP_HOST"] = "127.0.0.1"
    env["UNITARES_SERVER_PID_FILE"] = str(state_dir / ".mcp_server.pid")
    env["UNITARES_SERVER_LOCK_FILE"] = str(state_dir / ".mcp_server.lock")
    env.pop("UNITARES_BIND_ALL_INTERFACES", None)
    # continuity_token is HMAC-signed; the server only emits one when a
    # secret is configured. Provide a deterministic test secret so the
    # CLI tests can assert on the token field.
    env.setdefault("UNITARES_CONTINUITY_TOKEN_SECRET", "pytest-fixture-secret")
    # Teardown archives the identities each test minted. That is a write on
    # another agent, which needs operator standing (GHSA-r9q5-7j8h-82rr), so
    # the sacrificial server allowlists this token and _archive_test_agent
    # presents it.
    env["UNITARES_OPERATOR_TOKENS"] = _TEST_OPERATOR_TOKEN
    # Redirect the tool-usage tracker to a fresh tmp file so the subprocess
    # server doesn't read the developer-machine data/tool_usage.jsonl
    # (~1M lines / 177MB) on every process_update — that file is parsed
    # line-by-line by get_usage_stats and dominates CLI test wall-clock.
    env["UNITARES_TOOL_USAGE_LOG"] = str(state_dir / "tool_usage.jsonl")

    proc = subprocess.Popen(
        [sys.executable, str(REPO_ROOT / "src" / "mcp_server.py"),
         "--port", str(port), "--force"],
        env=env,
        cwd=str(REPO_ROOT),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )

    try:
        _wait_for_ready(url, timeout_s=60.0)
    except Exception:
        proc.terminate()
        try:
            _, stderr = proc.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            stderr = b""
        pytest.fail(
            f"test mcp_server failed to start on {url}\n"
            f"stderr:\n{stderr.decode(errors='replace')[:4000]}"
        )

    yield url

    proc.terminate()
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=5)


# The UUID of every identity a CLI onboard minted, keyed by the session file
# that test used, so cli_env's teardown can archive each one. The session file
# alone misses some: `reset` deletes it, and a second onboard overwrites the
# first one's uuid.
# session file -> {uuid: client_session_id} for every identity a test onboarded.
_ONBOARDED: dict[str, dict[str, str | None]] = {}


def _session_uuid(session_file: str) -> str | None:
    return _session_field(session_file, "uuid")


def _session_field(session_file: str, field: str) -> str | None:
    try:
        return json.loads(Path(session_file).read_text()).get(field) or None
    except (OSError, ValueError, AttributeError):
        return None


def _archive_test_agent(
    server_url: str, agent_uuid: str, client_session_id: str | None,
) -> dict:
    """Archive one test identity by UUID, as that identity, and return the result.

    Only a UUID names an archive target (TARGET_AGENT_UUID_REQUIRED refuses a
    label). force=true: the test is over, so the liveness guard, which exists
    so a sweep cannot strand a running workflow, has nothing to protect. The
    call carries the identity's own client_session_id because strict identity
    is the server default, and it refuses an unbound write.
    """
    arguments = {"action": "archive", "agent_id": agent_uuid, "force": True}
    if client_session_id:
        arguments["client_session_id"] = client_session_id
    req = urllib.request.Request(
        f"{server_url}/v1/tools/call",
        data=json.dumps({
            "name": "agent",
            "arguments": arguments,
        }).encode(),
        headers={
            "Content-Type": "application/json",
            "X-Unitares-Operator": _TEST_OPERATOR_TOKEN,
        },
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        body = json.loads(resp.read())
    return body.get("result") or body


@pytest.fixture
def cli_env(tmp_path, mcp_test_server):
    """Minimal env for the CLI: isolated test-server URL, unique per-test
    agent, temp session file.

    A unique agent name avoids collisions with the server's
    trajectory-verification guard when the test is rerun in the same
    governance_test database.

    Archives every identity the test onboarded, by UUID, on teardown so the
    test DB stays tidy, and errors the test if the server refuses one: an
    archive by display name was refused silently from #2532 on, leaving every
    one of them active in governance_test.
    """
    env = os.environ.copy()
    env["UNITARES_URL"] = mcp_test_server
    agent_name = _unique_agent_name()
    env["UNITARES_AGENT"] = agent_name
    session_file = str(tmp_path / "session.json")
    env["UNITARES_SESSION_FILE"] = session_file
    env["UNITARES_TIMEOUT"] = "30"
    yield env
    minted = _ONBOARDED.pop(session_file, {})
    current = _session_uuid(session_file)
    if current and current not in minted:
        minted[current] = _session_field(session_file, "client_session_id")
    refused = {}
    for agent_uuid, client_session_id in minted.items():
        result = _archive_test_agent(mcp_test_server, agent_uuid, client_session_id)
        if result.get("success") is not True:
            refused[agent_uuid] = result
    assert not refused, (
        f"teardown could not archive {agent_name}'s identities, so they stay "
        f"active in governance_test: {refused}"
    )


def _run(env, *args, check=True):
    result = subprocess.run(
        [str(CLI), *args],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    session_file = env.get("UNITARES_SESSION_FILE")
    if args and args[0] in ("onboard", "o") and result.returncode == 0 and session_file:
        minted = _session_uuid(session_file)
        if minted:
            _ONBOARDED.setdefault(session_file, {})[minted] = _session_field(
                session_file, "client_session_id"
            )
    if check and result.returncode != 0:
        raise AssertionError(
            f"CLI exited {result.returncode}\n"
            f"cmd: {args}\n"
            f"stdout:\n{result.stdout}\n"
            f"stderr:\n{result.stderr}"
        )
    return result


def test_cli_is_executable():
    assert CLI.exists(), f"missing {CLI}"
    assert os.access(CLI, os.X_OK), f"{CLI} is not executable"


def test_diag_reports_localhost_reachable(cli_env, mcp_test_server):
    result = _run(cli_env, "diag")
    assert f"UNITARES_URL    : {mcp_test_server}" in result.stdout
    assert f"UNITARES_AGENT  : {cli_env['UNITARES_AGENT']}" in result.stdout
    assert "Reachability    : OK" in result.stdout


def test_url_sanitization_strips_mcp_suffix(cli_env, mcp_test_server):
    """A stale URL with /mcp baked on should still hit the REST API."""
    cli_env["UNITARES_URL"] = f"{mcp_test_server}/mcp"
    result = _run(cli_env, "diag")
    # After sanitization, the printed URL must NOT contain /mcp.
    assert f"UNITARES_URL    : {mcp_test_server}" in result.stdout
    assert "/mcp" not in result.stdout.split("UNITARES_URL")[1].split("\n")[0]
    assert "Reachability    : OK" in result.stdout


def test_url_sanitization_strips_trailing_slash(cli_env, mcp_test_server):
    cli_env["UNITARES_URL"] = f"{mcp_test_server}/"
    result = _run(cli_env, "diag")
    assert f"UNITARES_URL    : {mcp_test_server}" in result.stdout


def test_unreachable_host_fails_cleanly_without_traceback(cli_env):
    """Dead host must exit non-zero with a readable error, not a python traceback."""
    # RFC 5737 TEST-NET-1 — guaranteed non-routable.
    cli_env["UNITARES_URL"] = "http://192.0.2.1:9"
    cli_env["UNITARES_TIMEOUT"] = "2"
    result = _run(cli_env, "health", check=False)
    assert result.returncode != 0
    assert "Traceback" not in result.stderr
    assert "error" in result.stderr.lower()


def test_health_reports_status_and_version(cli_env):
    result = _run(cli_env, "health")
    assert "Status:" in result.stdout
    assert "Version:" in result.stdout
    assert "DB:" in result.stdout


def test_tools_lists_core_governance_tools(cli_env):
    result = _run(cli_env, "tools")
    assert "Tools: 14/52" in result.stdout
    # The CLI reports the directly advertised progressive entry surface.
    assert " mode)" not in result.stdout
    for name in (
        "start_session",
        "identity",
        "sync_state",
        "record_result",
        "check_working_state",
        "search_shared_memory",
        "store_finding",
        "request_review",
        "consult",
        "list_tools",
        "describe_tool",
        "use_tool",
        "self_recovery",
    ):
        assert name in result.stdout, name
    assert "admin" not in result.stdout


def test_onboard_persists_session_and_continuity_token(cli_env, tmp_path):
    session_file = Path(cli_env["UNITARES_SESSION_FILE"])
    assert not session_file.exists()

    agent = cli_env["UNITARES_AGENT"]
    result = _run(cli_env, "onboard", agent, "pytest regression run")
    assert "Welcome:" in result.stdout
    assert "Session:" in result.stdout

    assert session_file.exists(), "onboard should create the session file"
    payload = json.loads(session_file.read_text())
    assert payload.get("agent_id") == agent
    assert payload.get("uuid"), "uuid not persisted"
    # Server returns client_session_id — CLI must persist it.
    assert payload.get("client_session_id"), "session id not persisted"
    # The token is retained for in-process proof-owned calls, not startup resume.
    assert payload.get("continuity_token"), "continuity token not persisted"
    # The session file carries client_session_id and continuity_token — group/
    # other-readable would leak them to any other local account.
    mode = stat.S_IMODE(session_file.stat().st_mode)
    assert mode == 0o600, f"session file must be 0600, got {oct(mode)}"


def test_metrics_after_onboard_shows_eisv(cli_env):
    _run(cli_env, "onboard", cli_env["UNITARES_AGENT"], "pytest")
    result = _run(cli_env, "metrics")
    assert "EISV:" in result.stdout
    assert "E=" in result.stdout and "I=" in result.stdout


def test_checkin_through_call_returns_a_verdict(cli_env):
    # A check-in is a plain tool call: `update` now manages the install.
    _run(cli_env, "onboard", cli_env["UNITARES_AGENT"], "pytest")
    result = _run(
        cli_env,
        "call",
        "process_agent_update",
        '{"response_text": "pytest regression cli check-in", "complexity": 0.2, "confidence": 0.75}',
    )
    body = json.loads(result.stdout)
    payload = body.get("result") or body
    assert body.get("success") is not False
    assert any(key in json.dumps(payload) for key in ('"action"', '"verdict"', '"decision"'))


def test_session_command_shows_config(cli_env, mcp_test_server):
    agent = cli_env["UNITARES_AGENT"]
    _run(cli_env, "onboard", agent, "pytest")
    result = _run(cli_env, "session")
    assert f"Agent ID:     {agent}" in result.stdout
    assert f"URL:          {mcp_test_server}" in result.stdout
    assert "UUID:" in result.stdout
    assert "Continuity:   present" in result.stdout


def test_reset_removes_session_file(cli_env):
    _run(cli_env, "onboard", cli_env["UNITARES_AGENT"], "pytest")
    session_file = Path(cli_env["UNITARES_SESSION_FILE"])
    assert session_file.exists()
    _run(cli_env, "reset")
    assert not session_file.exists()


# --- status -------------------------------------------------------------------
# UNITARES_RELEASE_CHECK=off in every status test: the release lookup hits
# api.github.com, which is nondeterministic under CI rate limits, and a status
# screen must be testable offline.


def test_status_renders_one_screen(cli_env):
    cli_env["UNITARES_RELEASE_CHECK"] = "off"
    result = _run(cli_env, "status")
    # Header always leads with the /health verdict and version.
    assert result.stdout.startswith("UNITARES ")
    assert "· v" in result.stdout.splitlines()[0]
    assert "db" in result.stdout.splitlines()[0]
    # The other panels render in some form on every server — real data,
    # "(unavailable ...)" degradation, or the residentless line — but the
    # section labels themselves must always be present.
    assert "Agents:" in result.stdout
    assert "Residents" in result.stdout
    # With the release check disabled, "unknown" must print nothing rather
    # than guess — no fabricated currency claim.
    assert "Release:" not in result.stdout


def test_status_json_is_machine_readable(cli_env):
    cli_env["UNITARES_RELEASE_CHECK"] = "off"
    result = _run(cli_env, "status", "--json")
    data = json.loads(result.stdout)
    assert data["health"].get("status")
    assert data["health"].get("version")
    # Panels may be null on an older server but the keys are the contract.
    assert "residents" in data
    assert "tiers" in data
    # A disabled check is its own state — "unknown" is reserved for a lookup
    # that ran and failed (offline, rate-limited, unparseable tag).
    assert data["release"]["comparison"] == "disabled"
    assert data["release"]["latest"] is None


def test_status_unknown_option_fails(cli_env):
    result = _run(cli_env, "status", "--verbose", check=False)
    assert result.returncode != 0
    assert "unknown status option" in result.stderr


def test_status_requires_reachable_server(cli_env):
    """/health is the one required panel — a dead server is an error, not a
    blank screen (and never a Python traceback)."""
    # RFC 5737 TEST-NET-1 — guaranteed non-routable.
    cli_env["UNITARES_URL"] = "http://192.0.2.1:9"
    cli_env["UNITARES_TIMEOUT"] = "2"
    cli_env["UNITARES_RELEASE_CHECK"] = "off"
    result = _run(cli_env, "status", check=False)
    assert result.returncode != 0
    assert "Traceback" not in result.stderr
    assert "error" in result.stderr.lower()


# --- status against a stub server ---------------------------------------------
# A canned-response HTTP stub pins the paths a live governance server cannot
# produce on demand: auth rejections, missing routes, release-tag comparisons,
# and malformed panel payloads. No governance DB needed — these run anywhere.


def _start_stub(routes):
    """Serve canned JSON per path. routes: {path: (status_code, payload)}."""
    import http.server
    import threading

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            # Match on the path, ignoring the query string: callers legitimately
            # append ?limit=/?window=, and a stub that 404s on those tests the
            # stub rather than the CLI. An exact-match route still wins, so a
            # test that wants to assert on query handling can register one.
            bare = self.path.split("?", 1)[0]
            code, payload = routes.get(
                self.path, routes.get(bare, (404, {"error": "not found"}))
            )
            data = json.dumps(payload).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_address[1]}"


HEALTH_STUB = {
    "status": "ok",
    "version": "1.2.3",
    "build_sha": "abc1234",
    "uptime": {"formatted": "5m"},
    "database": {"status": "connected"},
}


@pytest.fixture
def stub_env(tmp_path):
    """Env for stub-server tests: isolated session file and release cache so
    no test reads another's (or the developer's) cached state."""
    env = os.environ.copy()
    env["UNITARES_SESSION_FILE"] = str(tmp_path / "session.json")
    env["UNITARES_RELEASE_CACHE"] = str(tmp_path / "release-cache")
    env["UNITARES_TIMEOUT"] = "5"
    return env


def test_status_panels_render_real_data(stub_env):
    """The happy path must assert actual panel content, not just section
    labels — a route typo degrading to '(unavailable)' must fail this test."""
    server, url = _start_stub({
        "/health": (200, HEALTH_STUB),
        "/v1/residents": (200, {
            "success": True,
            "configured": ["ExampleResident"],
            "residents": [{
                "label": "ExampleResident", "status": "healthy",
                "verdict": "proceed", "silence_seconds": 42,
            }],
        }),
        "/v1/agents/tier_distribution": (200, {
            "success": True, "tiers": {"verified": 3, "unknown": 7},
            "total": 10, "earned": 3,
        }),
    })
    try:
        stub_env["UNITARES_URL"] = url
        stub_env["UNITARES_RELEASE_CHECK"] = "off"
        result = _run(stub_env, "status")
        assert f'Endpoint: {url}' in result.stdout
        assert json.loads(_run(stub_env, 'status', '--json').stdout)['endpoint'] == url
        # "unknown" is the no-tier bucket, rendered as "untiered", not as a
        # peer of the earned tiers.
        assert "10 total · 3 earned · 3 verified · 7 untiered" in result.stdout
        # Headline counts statuses (the endpoint emits one row per configured
        # label unconditionally, so row-count vs configured is a tautology).
        assert "1 configured · 1 healthy" in result.stdout
        assert "LABEL" in result.stdout and "LAST SIGNAL" in result.stdout
        assert "ExampleResident" in result.stdout
        assert "42s ago" in result.stdout
        assert "unavailable" not in result.stdout
    finally:
        server.shutdown()


def test_status_marks_overdue_and_event_driven_silence(stub_env):
    """A bare duration renders a 65x-overdue resident identically to an
    expected quiet one — the endpoint ships the discriminating fields, so
    the screen must use them."""
    server, url = _start_stub({
        "/health": (200, HEALTH_STUB),
        "/v1/residents": (200, {
            "success": True,
            "configured": ["A", "B", "C"],
            "residents": [
                {"label": "A", "status": "silent", "verdict": None,
                 "silence_seconds": 120000, "silence_threshold_seconds": 1800,
                 "event_driven": False},
                # Realistic: the endpoint computes status from silence vs
                # threshold regardless of event_driven, so a quiet
                # event-driven resident arrives marked "silent". The CLI
                # renders the server's status verbatim and only annotates the
                # timing — it must not overrule the server's verdict.
                {"label": "B", "status": "silent", "verdict": "proceed",
                 "silence_seconds": 120000, "silence_threshold_seconds": 1800,
                 "event_driven": True},
                {"label": "C", "status": "healthy", "verdict": "proceed",
                 "silence_seconds": 60, "silence_threshold_seconds": 1800,
                 "event_driven": False},
            ],
        }),
    })
    try:
        stub_env["UNITARES_URL"] = url
        stub_env["UNITARES_RELEASE_CHECK"] = "off"
        out = _run(stub_env, "status").stdout
        a_line = next(l for l in out.splitlines() if l.startswith("  A "))
        b_line = next(l for l in out.splitlines() if l.startswith("  B "))
        c_line = next(l for l in out.splitlines() if l.startswith("  C "))
        assert "(over threshold)" in a_line
        assert "(event-driven)" in b_line
        assert "(over threshold)" not in b_line
        assert "threshold" not in c_line and "event-driven" not in c_line
    finally:
        server.shutdown()


def test_status_renders_warming_up_on_health_503(stub_env):
    """The post-restart warmup window answers /health with 503 — the single
    most likely moment to run a status screen must render, not error."""
    server, url = _start_stub({
        "/health": (503, {"status": "warming_up",
                          "message": "Server is starting up"}),
    })
    try:
        stub_env["UNITARES_URL"] = url
        stub_env["UNITARES_RELEASE_CHECK"] = "off"
        result = _run(stub_env, "status")
        assert result.returncode == 0
        assert "warming up" in result.stdout
        assert f'Endpoint: {url}' in result.stdout
        assert "error" not in result.stderr.lower()
        # --json keeps its machine-readable contract during warmup: JSON on
        # stdout, exit 0 — never a plain-text line handed to a parser.
        jresult = _run(stub_env, "status", "--json")
        data = json.loads(jresult.stdout)
        assert data["health"]["status"] == "warming_up"
        assert data['endpoint'] == url
        assert data["residents"] is None and data["tiers"] is None
    finally:
        server.shutdown()


def test_status_endpoint_does_not_echo_basic_auth_credentials(stub_env):
    server, url = _start_stub({'/health': (200, HEALTH_STUB)})
    try:
        stub_env['UNITARES_URL'] = url.replace('http://', 'http://fixture-user:fixture-secret@')
        stub_env['UNITARES_RELEASE_CHECK'] = 'off'
        result = _run(stub_env, 'status', '--json')
        assert json.loads(result.stdout)['endpoint'] == url
        assert 'fixture-secret' not in result.stdout
        assert 'fixture-user' not in result.stdout
    finally:
        server.shutdown()


def test_status_distinguishes_auth_from_missing_route(stub_env):
    """/health is public but both panels are auth-gated: a 401 must say 'set
    UNITARES_TOKEN', never 'unavailable on this server' — the remediations
    differ (token vs upgrade) and misattribution sends the operator down the
    wrong one."""
    server, url = _start_stub({
        "/health": (200, HEALTH_STUB),
        "/v1/residents": (401, {"success": False, "error": "Unauthorized"}),
        "/v1/agents/tier_distribution": (401, {"success": False, "error": "Unauthorized"}),
    })
    try:
        stub_env["UNITARES_URL"] = url
        stub_env["UNITARES_RELEASE_CHECK"] = "off"
        result = _run(stub_env, "status")
        assert "auth required — set UNITARES_TOKEN" in result.stdout
        assert "unavailable on this server" not in result.stdout
        data = json.loads(_run(stub_env, "status", "--json").stdout)
        assert data["auth_required"] is True
    finally:
        server.shutdown()


def test_status_missing_routes_degrade_as_old_server(stub_env):
    server, url = _start_stub({"/health": (200, HEALTH_STUB)})
    try:
        stub_env["UNITARES_URL"] = url
        stub_env["UNITARES_RELEASE_CHECK"] = "off"
        result = _run(stub_env, "status")
        assert result.stdout.count("(unavailable on this server)") == 2
        assert "auth required" not in result.stdout
    finally:
        server.shutdown()


def test_status_survives_malformed_panel_payloads(stub_env):
    """Defensive rendering: non-dict database, null resident rows, and a
    string configured field must not traceback."""
    server, url = _start_stub({
        "/health": (200, {"status": "ok", "version": "1.2.3",
                          "uptime": "weird", "database": "connected"}),
        "/v1/residents": (200, {"success": True, "configured": "oops",
                                "residents": [None, {"label": "X"}]}),
        "/v1/agents/tier_distribution": (200, {"success": True, "tiers": None}),
    })
    try:
        stub_env["UNITARES_URL"] = url
        stub_env["UNITARES_RELEASE_CHECK"] = "off"
        result = _run(stub_env, "status")
        assert "Traceback" not in result.stderr
        assert "0 configured" in result.stdout
    finally:
        server.shutdown()


@pytest.mark.parametrize(
    ("running", "tag", "comparison", "text_fragment"),
    [
        ("1.2.3", "v9.9.9", "behind", "v9.9.9 available (running v1.2.3)"),
        ("1.2.3", "v1.2.3", "current", "current (v1.2.3 is latest)"),
        ("9.9.9", "v1.2.3", "ahead", "ahead of v1.2.3 (development build)"),
        # Unequal component counts pad with zeros: v1.2 == 1.2.0, no false
        # ahead/behind claim from tuple-length ordering.
        ("1.2.0", "v1.2", "current", "current (v1.2 is latest)"),
        # Non-numeric tags degrade to unknown — no release line at all.
        ("1.2.3", "v1.2.3-rc1", "unknown", None),
    ],
)
def test_status_release_comparison(stub_env, running, tag, comparison, text_fragment):
    server, url = _start_stub({
        "/health": (200, {**HEALTH_STUB, "version": running}),
        "/latest": (200, {"tag_name": tag}),
    })
    try:
        stub_env["UNITARES_URL"] = url
        stub_env["UNITARES_RELEASE_URL"] = f"{url}/latest"
        data = json.loads(_run(stub_env, "status", "--json").stdout)
        assert data["release"]["comparison"] == comparison
        text = _run(stub_env, "status").stdout
        if text_fragment is None:
            assert "Release:" not in text
        else:
            assert text_fragment in text
    finally:
        server.shutdown()


def test_status_release_check_result_is_cached(stub_env):
    """watch -n5 must not burn GitHub's 60/h unauthenticated quota: after one
    lookup, a second run within the TTL uses the cache — even if the release
    endpoint has since become unreachable."""
    server, url = _start_stub({
        "/health": (200, HEALTH_STUB),
        "/latest": (200, {"tag_name": "v9.9.9"}),
    })
    try:
        stub_env["UNITARES_URL"] = url
        stub_env["UNITARES_RELEASE_URL"] = f"{url}/latest"
        first = _run(stub_env, "status")
        assert "v9.9.9 available" in first.stdout
        # Dead release endpoint, warm cache: the line must survive.
        stub_env["UNITARES_RELEASE_URL"] = "http://192.0.2.1:9/latest"
        second = _run(stub_env, "status")
        assert "v9.9.9 available" in second.stdout
    finally:
        server.shutdown()


def test_status_rejects_mixed_option_soup(stub_env):
    """Every argument is validated, not just the first — `--json --verbose`
    must fail loudly instead of silently ignoring the extra."""
    server, url = _start_stub({"/health": (200, HEALTH_STUB)})
    try:
        stub_env["UNITARES_URL"] = url
        stub_env["UNITARES_RELEASE_CHECK"] = "off"
        result = _run(stub_env, "status", "--json", "--verbose", check=False)
        assert result.returncode != 0
        assert "unknown status option" in result.stderr
    finally:
        server.shutdown()


def _run_parser(parser_name: str, body: dict):
    """Invoke a CLI parser function by sourcing the script and piping a
    synthetic response body. Returns the CompletedProcess.

    This is how we regression-test the nested-success-false handling
    (trajectory_required and friends) without needing the live server to
    actually produce that response, which depends on an agent having an
    established trajectory — something hard to stage deterministically in
    a unit test against a shared dev database.
    """
    script = (
        f". {CLI} help >/dev/null 2>&1; "
        f"cat | {parser_name}"
    )
    return subprocess.run(
        ["bash", "-c", script],
        input=json.dumps(body),
        capture_output=True,
        text=True,
        timeout=10,
    )


def _source_cli_and_run(script: str, env: dict[str, str]):
    """Source scripts/unitares, override shell functions, and run a snippet."""
    wrapped = f". {CLI} help >/dev/null 2>&1; {script}"
    return subprocess.run(
        ["bash", "-c", wrapped],
        env=env,
        capture_output=True,
        text=True,
        timeout=10,
    )


def test_parse_onboard_detects_nested_success_false():
    """Regression for the silent-failure bug: when the server returns
    result.success:false (e.g. established trajectory), parse_onboard
    must exit non-zero with a readable error and hint, not print
    "Welcome: onboarded" and return success.

    This was the bug that caused test_onboard_persists_session_and_
    continuity_token to fail in the full suite on 2026-04-10: the CLI
    wrote an empty session file because it treated a tool-level error
    as success.
    """
    response = {
        "name": "onboard",
        "success": True,  # outer envelope is "OK"
        "result": {
            "success": False,  # but the tool itself failed
            "error": "Identity 'cli-test' has an established trajectory.",
            "recovery": {
                "reason": "trajectory_required",
                "hint": "Provide trajectory_signature or use force_new=true",
            },
        },
    }
    result = _run_parser("parse_onboard", response)
    assert result.returncode != 0, (
        "parse_onboard must exit non-zero on nested success:false\n"
        f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
    )
    assert "Traceback" not in result.stderr
    assert "trajectory" in result.stderr.lower()
    assert "hint:" in result.stderr.lower()


def test_parse_onboard_accepts_valid_response():
    """Happy path for the parser: success:true, expected fields present."""
    response = {
        "name": "onboard",
        "success": True,
        "result": {
            "success": True,
            "welcome": "Welcome! Session established.",
            "display_name": "cli-happy-path",
            "agent_id": "mcp_20260410",
            "uuid": "11111111-2222-3333-4444-555555555555",
        },
    }
    result = _run_parser("parse_onboard", response)
    assert result.returncode == 0, f"stderr:\n{result.stderr}"
    assert "Welcome" in result.stdout
    assert "cli-happy-path" in result.stdout
    assert "11111111" in result.stdout


def test_curl_post_tool_does_not_inject_continuity_when_force_new(tmp_path):
    """S1-b: startup onboard sends force_new + lineage, not cached token/session."""
    session_file = tmp_path / "session.json"
    include_session_file = tmp_path / "include-session.txt"
    session_file.write_text(json.dumps({
        "uuid": "parent-uuid",
        "client_session_id": "cached-session",
        "continuity_token": "cached-token",
    }))
    env = os.environ.copy()
    env["UNITARES_SESSION_FILE"] = str(session_file)
    env["UNITARES_AGENT"] = "cli-unit"
    env["INCLUDE_SESSION_FILE"] = str(include_session_file)

    script = (
        "_curl_fetch() { printf '%s' \"$4\" > \"$INCLUDE_SESSION_FILE\"; printf '%s' \"$3\"; }; "
        "_curl_post_tool onboard '{\"force_new\": true, \"parent_agent_id\": \"parent-uuid\"}'"
    )
    result = _source_cli_and_run(script, env)
    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    args = payload["arguments"]
    assert args["force_new"] is True
    assert args["parent_agent_id"] == "parent-uuid"
    assert "client_session_id" not in args
    assert "continuity_token" not in args
    assert include_session_file.read_text() == "0"


def test_curl_post_tool_does_not_auto_inject_continuity_token(tmp_path):
    """S2/S3: ordinary calls use client_session_id, not token auto-injection."""
    session_file = tmp_path / "session.json"
    session_file.write_text(json.dumps({
        "uuid": "parent-uuid",
        "client_session_id": "cached-session",
        "continuity_token": "cached-token",
    }))
    env = os.environ.copy()
    env["UNITARES_SESSION_FILE"] = str(session_file)
    env["UNITARES_AGENT"] = "cli-unit"

    script = (
        "_curl_fetch() { printf '%s' \"$3\"; }; "
        "_curl_post_tool process_agent_update '{\"response_text\": \"hi\"}'"
    )
    result = _source_cli_and_run(script, env)
    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    args = payload["arguments"]
    assert args["client_session_id"] == "cached-session"
    assert "continuity_token" not in args


@pytest.mark.parametrize("force_arg", ["", "force", "--force"])
def test_cmd_onboard_does_not_infer_lineage_from_cache(tmp_path, force_arg):
    """Cached identities and lineage must not become a fresh caller's ancestry."""
    session_file = tmp_path / "session.json"
    capture = tmp_path / "payload.json"
    include_session_file = tmp_path / "include-session.txt"
    session_file.write_text(json.dumps({
        "uuid": "parent-uuid",
        "client_session_id": "cached-session",
        "continuity_token": "cached-token",
        "parent_agent_id": "older-parent-uuid",
        "spawn_reason": "compaction",
    }))
    env = os.environ.copy()
    env["UNITARES_SESSION_FILE"] = str(session_file)
    env["UNITARES_AGENT"] = "cli-unit"
    env["CAPTURE"] = str(capture)
    env["INCLUDE_SESSION_FILE"] = str(include_session_file)

    response = json.dumps({
        "success": True,
        "result": {
            "success": True,
            "welcome": "Welcome",
            "display_name": "cli-unit",
            "agent_id": "mcp_cli_unit",
            "uuid": "child-uuid",
            "client_session_id": "child-session",
            "continuity_token": "child-token",
        },
    })
    script = (
        "_curl_fetch() { printf '%s' \"$3\" > \"$CAPTURE\"; "
        "printf '%s' \"$4\" > \"$INCLUDE_SESSION_FILE\"; "
        f"printf '%s' '{response}'; }}; "
        f"cmd_onboard cli-unit pytest {force_arg}"
    )
    result = _source_cli_and_run(script, env)
    assert result.returncode == 0, result.stderr

    payload = json.loads(capture.read_text())
    args = payload["arguments"]
    assert args["force_new"] is True
    assert args["name"] == "cli-unit"
    assert args["purpose"] == "pytest"
    assert "parent_agent_id" not in args
    assert "spawn_reason" not in args
    assert "client_session_id" not in args
    assert "continuity_token" not in args
    assert include_session_file.read_text() == "0"

    written = json.loads(session_file.read_text())
    assert written["uuid"] == "child-uuid"
    assert written["client_session_id"] == "child-session"
    assert written["continuity_token"] == "child-token"
    assert "parent_agent_id" not in written
    assert "spawn_reason" not in written


def test_onboard_with_force_creates_fresh_identity(cli_env):
    """Passing 'force' as the 3rd arg should set force_new=true and let
    the same agent name re-onboard cleanly."""
    agent = cli_env["UNITARES_AGENT"]
    _run(cli_env, "onboard", agent, "pytest force-first")

    result = _run(cli_env, "onboard", agent, "pytest force-second", "force")
    assert "Welcome:" in result.stdout
    second = json.loads(Path(cli_env["UNITARES_SESSION_FILE"]).read_text())
    assert second.get("client_session_id"), "force onboard should persist a new session id"
    assert "parent_agent_id" not in second, "force onboard should ignore cached lineage"
    # The continuity token must be present (value may or may not differ;
    # what we care about is that the path didn't silently produce an empty
    # write, which is what the trajectory-required regression was about).
    assert second.get("continuity_token")


def test_call_command_returns_pretty_json(cli_env):
    result = _run(cli_env, "call", "get_governance_metrics", "{}")
    # Pretty-printed JSON should be parseable.
    try:
        parsed = json.loads(result.stdout)
    except json.JSONDecodeError:
        pytest.fail(f"call output is not valid JSON:\n{result.stdout}")
    assert parsed.get("name") == "get_governance_metrics"
    assert "result" in parsed


def test_call_with_invalid_json_arguments_errors_cleanly(cli_env):
    result = _run(cli_env, "call", "get_governance_metrics", "{not-json}", check=False)
    assert result.returncode != 0
    assert "Traceback" not in result.stderr
    assert "invalid JSON" in result.stderr or "error" in result.stderr.lower()


# --- agent ---------------------------------------------------------------------
# Drill-in for one agent. Built on GET /v1/agents/<id>/history because that route
# is path-scoped; /v1/eisv/latest and /v1/eisv/recent accept an agent_id query
# param and silently ignore it, returning whatever the broadcaster saw last
# across the whole fleet (verified live 2026-08-28: `recent?agent_id=X&limit=5`
# came back with events from four different agents). Rendering another agent's
# vector under this one's heading is the failure this command exists to avoid.

AGENT_ID = "11111111-2222-3333-4444-555555555555"


def _history(points, agent_id=AGENT_ID, total=None, summary=None):
    return {
        "success": True,
        "agent_id": agent_id,
        "mode": "recent",
        "count": len(points),
        "total": total if total is not None else len(points),
        "observation_summary": summary
        or {"state_rows": len(points), "agent_reports": len(points),
            "substrate_rows": 0, "other_rows": 0},
        "points": points,
    }


def _point(e=0.5, i=0.5, s=0.5, v=0.0, t="2026-08-28T12:00:00+00:00", verdict="proceed"):
    return {"E": e, "I": i, "S": s, "V": v, "coherence": 0.5, "risk": 0.1,
            "verdict": verdict, "epistemic_class": "agent_report", "t": t}


def test_agent_renders_state_and_trajectory(stub_env):
    pts = [_point(e=0.1), _point(e=0.5), _point(e=0.9, verdict="guide")]
    server, url = _start_stub({
        f"/v1/agents/{AGENT_ID}/history": (200, _history(pts, total=99)),
        "/v1/residents": (200, {"success": True, "configured": [], "residents": []}),
    })
    try:
        stub_env["UNITARES_URL"] = url
        out = _run(stub_env, "agent", AGENT_ID).stdout
        assert AGENT_ID in out
        assert "E 0.90" in out            # latest point, not the first
        assert "guide" in out
        assert "3 shown of 99" in out
        assert "3 agent-authored" in out  # composition, not just a count
    finally:
        server.shutdown()


def test_agent_accepts_a_resident_label(stub_env):
    """`unitares status` prints labels, so the handle an operator has is a
    label — but resolution goes through the roster, never a lookup-by-label
    against the identity store."""
    server, url = _start_stub({
        f"/v1/agents/{AGENT_ID}/history": (200, _history([_point()])),
        "/v1/residents": (200, {"success": True, "configured": ["Lumen"],
                                "residents": [{"label": "Lumen", "agent_id": AGENT_ID}]}),
    })
    try:
        stub_env["UNITARES_URL"] = url
        out = _run(stub_env, "agent", "lumen").stdout   # case-insensitive
        assert AGENT_ID in out and "Lumen" in out
    finally:
        server.shutdown()


def test_agent_refuses_when_the_server_answers_about_someone_else(stub_env):
    """The guard the whole command is shaped around: an endpoint that answers
    about a different agent must not be rendered under the requested heading."""
    other = "99999999-8888-7777-6666-555555555555"
    server, url = _start_stub({
        f"/v1/agents/{AGENT_ID}/history": (200, _history([_point()], agent_id=other)),
        "/v1/residents": (200, {"success": True, "configured": [], "residents": []}),
    })
    try:
        stub_env["UNITARES_URL"] = url
        result = _run(stub_env, "agent", AGENT_ID, check=False)
        assert result.returncode != 0
        assert "refusing" in result.stderr
        assert other in result.stderr
    finally:
        server.shutdown()


def test_agent_with_no_state_says_so_plainly(stub_env):
    """An identity can exist without ever checking in — minted by
    authentication, never used. That is a real state, not an error."""
    server, url = _start_stub({
        f"/v1/agents/{AGENT_ID}/history": (200, _history([], total=0)),
        "/v1/residents": (200, {"success": True, "configured": [], "residents": []}),
    })
    try:
        stub_env["UNITARES_URL"] = url
        result = _run(stub_env, "agent", AGENT_ID)
        assert result.returncode == 0
        assert "No governance state recorded" in result.stdout
    finally:
        server.shutdown()


def test_agent_flat_series_renders_flat(stub_env):
    """A resident that never moves is a different story from one that
    oscillates, so a constant series must not be scaled into false variation."""
    server, url = _start_stub({
        f"/v1/agents/{AGENT_ID}/history": (200, _history([_point(e=0.5) for _ in range(6)])),
        "/v1/residents": (200, {"success": True, "configured": [], "residents": []}),
    })
    try:
        stub_env["UNITARES_URL"] = url
        line = next(l for l in _run(stub_env, "agent", AGENT_ID).stdout.splitlines()
                    if l.strip().startswith("E "))
        bar = line.split()[1]
        assert len(set(bar)) == 1, f"flat series rendered as variation: {bar!r}"
    finally:
        server.shutdown()


def test_agent_json_is_machine_readable(stub_env):
    server, url = _start_stub({
        f"/v1/agents/{AGENT_ID}/history": (200, _history([_point()])),
        "/v1/residents": (200, {"success": True, "configured": [], "residents": []}),
    })
    try:
        stub_env["UNITARES_URL"] = url
        data = json.loads(_run(stub_env, "agent", AGENT_ID, "--json").stdout)
        assert data["agent_id"] == AGENT_ID
        # Named for what it verifies: the id round-tripped unchanged. The
        # endpoint echoes its path segment, so this is not an independent
        # confirmation of identity and the field name must not imply one.
        assert data["id_echoed_unchanged"] is True
        assert data["history"]["points"]
    finally:
        server.shutdown()


def test_agent_requests_the_documented_limit(stub_env):
    """Pin the limit: nothing else asserts it, so it could drift silently.
    Registered as an exact path+query route, which only matches if the CLI
    sends precisely this."""
    server, url = _start_stub({
        f"/v1/agents/{AGENT_ID}/history?limit=200": (200, _history([_point()])),
        "/v1/residents": (200, {"success": True, "configured": [], "residents": []}),
    })
    try:
        stub_env["UNITARES_URL"] = url
        assert _run(stub_env, "agent", AGENT_ID).returncode == 0
    finally:
        server.shutdown()


def test_agent_flat_series_still_shows_gaps(stub_env):
    """A missing reading inside an otherwise-flat run must render as a gap.
    Filling it with the flat block reports data that was never recorded — the
    same false signal the flat-series handling exists to prevent, for absence
    instead of variation."""
    pts = [_point(e=0.5), _point(e=None), _point(e=0.5)]
    server, url = _start_stub({
        f"/v1/agents/{AGENT_ID}/history": (200, _history(pts)),
        "/v1/residents": (200, {"success": True, "configured": [], "residents": []}),
    })
    try:
        stub_env["UNITARES_URL"] = url
        line = next(l for l in _run(stub_env, "agent", AGENT_ID).stdout.splitlines()
                    if l.strip().startswith("E "))
        assert " " in line.split("E", 1)[1].strip(), f"gap was filled in: {line!r}"
    finally:
        server.shutdown()


def test_agent_roster_failure_is_not_reported_as_missing_state(stub_env):
    """If /v1/residents fails and a label was given, the label cannot resolve.
    Passing it on yields an empty history that reads as 'never checked in' —
    a confident, specific, wrong explanation."""
    server, url = _start_stub({
        "/v1/residents": (503, {"error": "unavailable"}),
        f"/v1/agents/Lumen/history": (200, _history([], total=0)),
    })
    try:
        stub_env["UNITARES_URL"] = url
        result = _run(stub_env, "agent", "Lumen", check=False)
        assert result.returncode != 0
        assert "cannot be resolved" in result.stderr
        assert "No governance state" not in result.stdout
    finally:
        server.shutdown()


def test_agent_argument_errors(stub_env):
    for args, expect in (
        ((), "usage:"),
        (("a", "b"), "not two"),
        (("x", "--bogus"), "unknown agent option"),
    ):
        result = _run(stub_env, "agent", *args, check=False)
        assert result.returncode != 0
        assert expect in result.stderr


@pytest.mark.parametrize("mode", ["progressive"])
def test_ci_probe_sees_complete_live_mcp_catalog(mcp_test_server, mode):
    probe = (REPO_ROOT / "scripts/ci/check_mcp_tool_surface.py").read_text()
    result = subprocess.run(
        [sys.executable, "-", "--mode", mode, "--url", mcp_test_server + "/mcp/"],
        input=probe, text=True, capture_output=True, cwd=REPO_ROOT, timeout=40,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "PASS:" in result.stdout


def test_parse_tools_reads_the_body_on_stdin_not_the_environment():
    """The /v1/tools payload outgrew MAX_ARG_STRLEN (128 KiB on Linux).

    Passing it through the environment made `unitares tools` exit 126 with
    "Argument list too long" once descriptions, schemas and annotations for
    50 tools were serialised together. The other parse_* helpers read small
    fixed-shape payloads; this one scales with the catalog, so it must stay
    on stdin. See scripts/unitares parse_tools.
    """
    source = CLI.read_text()
    start = source.index("parse_tools() {")
    body = source[start:source.index("\n}\n", start)]
    assert 'BODY="$body"' not in body, (
        "parse_tools passes the /v1/tools response through the environment; "
        "a single env var is capped at 128 KiB on Linux and the payload is larger"
    )
    assert "sys.stdin.read()" in body



# --- install commands (Docker Compose installs) ----------------------------------
#
# Fake `launchctl` and `docker` on PATH stand in for the host, so these run the
# real script on any machine, including one with a launchd install.

def _fake_bin(tmp_path, *, launchd: bool, compose: bool, services: str = "governance-mcp", stop_fails: bool = False, ps_fails: bool = False):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    log = tmp_path / "docker.log"
    (bin_dir / "launchctl").write_text(f"#!/bin/sh\nexit {0 if launchd else 1}\n")
    (bin_dir / "docker").write_text(
        "#!/bin/sh\n"
        f"echo \"$*\" >> {log}\n"
        f"[ \"$1 $2\" = \"compose version\" ] && exit {0 if compose else 1}\n"
        f"case \"$*\" in *\"ps -a --services\"*) printf '%s\\n' '{services}' ;; esac\n"
        f"case \"$*\" in *\" stop \"*) exit {1 if stop_fails else 0} ;; esac\n"
        f"case \"$*\" in *\"ps --status running\"*) exit {1 if ps_fails else 0} ;; esac\n"
        "exit 0\n"
    )
    for f in bin_dir.iterdir():
        f.chmod(0o755)
    env = os.environ.copy()
    env["PATH"] = f"{bin_dir}:{env['PATH']}"
    return env, log


def _local_remote(tmp_path, env):
    """A bare repo with release tag v1.0.0, used as the update remote, so the
    update tests never reach the network."""
    remote = tmp_path / "remote.git"
    work = tmp_path / "work"
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
    subprocess.run(["git", "init", "-q", "--bare", str(remote)], check=True)
    subprocess.run(["git", "init", "-q", str(work)], check=True)
    subprocess.run([*git, "-C", str(work), "commit", "-q", "--allow-empty", "-m", "release"], check=True)
    subprocess.run([*git, "-C", str(work), "tag", "-a", "v1.0.0", "-m", "v1.0.0"], check=True)
    subprocess.run(["git", "-C", str(work), "push", "-q", str(remote), "HEAD:refs/heads/main", "--tags"], check=True)
    env["UNITARES_UPDATE_REMOTE"] = str(remote)
    return env


def _cli(env, *args):
    return subprocess.run([str(CLI), *args], env=env, capture_output=True, text=True, timeout=60)


@pytest.mark.parametrize("command", [["start"], ["stop"], ["logs"], ["model"], ["update", "--check"]])
def test_install_commands_refuse_a_launchd_install(tmp_path, command):
    if sys.platform != "darwin":
        pytest.skip("the launchd guard applies on macOS only")
    env, log = _fake_bin(tmp_path, launchd=True, compose=True)
    result = _cli(env, *command)
    assert result.returncode == 1
    assert "launchd service" in result.stderr
    assert not log.exists() or "up" not in log.read_text()


@pytest.mark.parametrize("command", [["start"], ["update", "--check"]])
def test_install_commands_need_docker_compose(tmp_path, command):
    env, _ = _fake_bin(tmp_path, launchd=False, compose=False)
    result = _cli(env, *command)
    assert result.returncode == 1
    assert "Docker Compose is not available" in result.stderr


@pytest.mark.parametrize("command", [["stop"], ["logs"], ["update", "--check"]])
def test_commands_on_a_running_stack_need_one_started_here(tmp_path, command):
    env, _ = _fake_bin(tmp_path, launchd=False, compose=True, services="")
    result = _cli(env, *command)
    assert result.returncode == 1
    assert "has been started from" in result.stderr


def test_start_runs_compose_for_this_checkout(tmp_path):
    env, log = _fake_bin(tmp_path, launchd=False, compose=True)
    result = _cli(env, "start")
    assert result.returncode == 0, result.stderr
    assert f"compose --project-directory {CLI.resolve().parent.parent} up -d --wait" in log.read_text()


def test_update_check_reports_without_changing_anything(tmp_path):
    env, log = _fake_bin(tmp_path, launchd=False, compose=True)
    env = _local_remote(tmp_path, env)
    result = _cli(env, "update", "--check", "--to", "v1.0.0")
    assert result.returncode == 0, result.stderr
    assert "Target:    v1.0.0" in result.stdout
    assert "Run 'unitares update' to move to v1.0.0" in result.stdout
    calls = log.read_text()
    assert " up " not in calls and " exec " not in calls


def test_update_names_the_installed_release_not_the_sdk_tag():
    """A release commit carries both vX.Y.Z and sdk-vX.Y.Z; a bare
    `describe --tags --exact-match` printed "Installed: sdk-v0.5.0" for a v3.4.0
    install (seen in the Install Launcher CI run). Pin the release-tag match."""
    source = CLI.read_text()
    start = source.index("cmd_update() {")
    body = source[start:source.index("\n}\n", start)]
    assert "describe --tags --exact-match --match 'v[0-9]*'" in body


def test_update_names_a_target_the_remote_does_not_have(tmp_path):
    env, log = _fake_bin(tmp_path, launchd=False, compose=True)
    env = _local_remote(tmp_path, env)
    result = _cli(env, "update", "--check", "--to", "v99.0.0")
    assert result.returncode == 1
    assert "no tag or branch named v99.0.0" in result.stderr


def test_update_without_a_terminal_needs_yes(tmp_path):
    env, log = _fake_bin(tmp_path, launchd=False, compose=True)
    env = _local_remote(tmp_path, env)
    result = subprocess.run([str(CLI), "update", "--to", "v1.0.0"], env=env, capture_output=True,
                            text=True, timeout=60, stdin=subprocess.DEVNULL)
    # Refused before touching anything: by the terminal check, or first by the
    # clean-tree check when this checkout has local edits.
    assert result.returncode == 1
    assert "re-run with --yes" in result.stderr or "local changes to tracked files" in result.stderr
    assert " up " not in log.read_text()


def test_update_rejects_unknown_options(tmp_path):
    env, _ = _fake_bin(tmp_path, launchd=False, compose=True)
    result = _cli(env, "update", "--bogus")
    assert result.returncode == 2


def test_model_no_docker_needs_no_stack(tmp_path):
    env, log = _fake_bin(tmp_path, launchd=True, compose=False)
    env["OLLAMA_HOST_URL"] = "http://127.0.0.1:9"   # nothing listens: discovery fails cleanly
    result = _cli(env, "model", "--no-docker", "--yes")
    assert "launchd service" not in result.stderr
    assert "No model server answered" in result.stdout


def test_psql_shim_runs_inside_the_database_container(tmp_path):
    # Build the shim the way `update` does and check what it hands to docker.
    env, log = _fake_bin(tmp_path, launchd=False, compose=True)
    env.pop("PGPASSWORD", None)   # a set PGPASSWORD adds `-e PGPASSWORD` (the export path)
    shim_dir = tmp_path / "shim"
    shim_dir.mkdir()
    script = f'''
eval "$(sed -n '/^_repo_root()/,/^}}/p;/^_write_psql_shim()/,/^}}/p' "{CLI}")"
_write_psql_shim "{shim_dir}"
'''
    subprocess.run(["bash", "-c", script], env=env, check=True, timeout=30)
    sql = tmp_path / "070_x.sql"
    sql.write_text("SELECT 1;\n")
    subprocess.run([str(shim_dir / "psql"), "postgresql://u:p@localhost:5432/db", "-f", str(sql)],
                   env=env, check=True, timeout=30)
    call = log.read_text().strip().splitlines()[-1]
    assert "exec -T postgres-age psql postgresql://u:p@localhost:5432/db -f -" in call
    assert str(sql) not in call   # the host path never reaches the container



@pytest.mark.parametrize("flag", ["--help", "-h"])
def test_model_help_needs_no_stack(tmp_path, flag):
    env, _ = _fake_bin(tmp_path, launchd=True, compose=False)
    result = _cli(env, "model", flag)
    assert result.returncode == 0
    assert "--no-docker" in result.stdout
    assert "launchd service" not in result.stderr



def test_settings_prefer_an_exported_value_over_dot_env(tmp_path):
    # Compose resolves an exported variable before .env; the CLI must agree,
    # or migrations use the wrong password and the health probe the wrong port.
    script = f'''
eval "$(sed -n '/^_repo_root()/,/^}}/p;/^_env_value()/,/^}}/p' "{CLI}")"
_env_value GOVERNANCE_HOST_PORT 8767
'''
    env = os.environ.copy()
    env["GOVERNANCE_HOST_PORT"] = "18767"
    out = subprocess.run(["bash", "-c", script], env=env, capture_output=True, text=True, check=True)
    assert out.stdout == "18767"
    env.pop("GOVERNANCE_HOST_PORT")
    out = subprocess.run(["bash", "-c", script], env=env, capture_output=True, text=True, check=True)
    assert out.stdout == "8767"   # no export, no .env in a clean checkout: the default


def _checkout_on_release(tmp_path):
    """A throwaway checkout holding a copy of the CLI, on annotated tag v1.0.0,
    with a bare remote that has the same tag: the already-on-target case."""
    repo = tmp_path / "install"
    (repo / "scripts").mkdir(parents=True)
    (repo / "scripts" / "unitares").write_text(CLI.read_text())
    (repo / "scripts" / "unitares").chmod(0o755)
    (repo / "docker-compose.yml").write_text("services: {}\n")
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-C", str(repo)]
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run([*git, "add", "-A"], check=True)
    subprocess.run([*git, "commit", "-q", "-m", "release"], check=True)
    subprocess.run([*git, "tag", "-a", "v1.0.0", "-m", "v1.0.0"], check=True)
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "clone", "-q", "--bare", str(repo), str(remote)], check=True)
    return repo, remote


def test_check_on_the_target_release_starts_nothing(tmp_path):
    env, log = _fake_bin(tmp_path, launchd=False, compose=True)
    repo, remote = _checkout_on_release(tmp_path)
    env["UNITARES_UPDATE_REMOTE"] = str(remote)
    result = subprocess.run([str(repo / "scripts" / "unitares"), "update", "--check", "--to", "v1.0.0"],
                            env=env, capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr
    assert "Already on v1.0.0" in result.stdout
    assert "database is not running" in result.stdout
    assert " up " not in log.read_text()


def test_local_edits_block_migrations_even_on_the_target_release(tmp_path):
    env, log = _fake_bin(tmp_path, launchd=False, compose=True)
    repo, remote = _checkout_on_release(tmp_path)
    env["UNITARES_UPDATE_REMOTE"] = str(remote)
    (repo / "docker-compose.yml").write_text("services: {edited: {}}\n")   # a tracked local edit
    result = subprocess.run([str(repo / "scripts" / "unitares"), "update", "--to", "v1.0.0", "--yes"],
                            env=env, capture_output=True, text=True, timeout=60)
    assert result.returncode == 1
    assert "local changes to tracked files" in result.stderr
    assert " up " not in log.read_text() and " exec " not in log.read_text()



def test_untracked_migration_files_block_the_update(tmp_path):
    env, log = _fake_bin(tmp_path, launchd=False, compose=True)
    repo, remote = _checkout_on_release(tmp_path)
    env["UNITARES_UPDATE_REMOTE"] = str(remote)
    stray = repo / "db" / "postgres" / "migrations"
    stray.mkdir(parents=True)
    (stray / "999_local_experiment.sql").write_text("DROP TABLE everything;\n")
    result = subprocess.run([str(repo / "scripts" / "unitares"), "update", "--to", "v1.0.0", "--yes"],
                            env=env, capture_output=True, text=True, timeout=60)
    assert result.returncode == 1
    assert "999_local_experiment.sql" in result.stderr
    assert " up " not in log.read_text() and " exec " not in log.read_text()


def test_on_the_target_release_nothing_starts_before_confirmation(tmp_path):
    env, log = _fake_bin(tmp_path, launchd=False, compose=True)
    repo, remote = _checkout_on_release(tmp_path)
    env["UNITARES_UPDATE_REMOTE"] = str(remote)
    result = subprocess.run([str(repo / "scripts" / "unitares"), "update", "--to", "v1.0.0"],
                            env=env, capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL)
    assert result.returncode == 1
    assert "re-run with --yes" in result.stderr
    assert " up " not in log.read_text()


def test_migration_uri_encodes_credentials(tmp_path):
    script = f'''
eval "$(sed -n '/^_repo_root()/,/^}}/p;/^_env_value()/,/^}}/p;/^_migration_db_url()/,/^}}/p' "{CLI}")"
_migration_db_url
'''
    env = os.environ.copy()
    env.update(POSTGRES_USER="gov user", POSTGRES_PASSWORD="p@ss/w#rd%", POSTGRES_DB="governance")
    out = subprocess.run(["bash", "-c", script], env=env, capture_output=True, text=True, check=True)
    assert out.stdout.strip() == "postgresql://gov%20user:p%40ss%2Fw%23rd%25@localhost:5432/governance"


def test_migration_wrapper_forwards_quiescence_attestation():
    script = f'''
eval "$(sed -n '/^_migrations()/,/^}}/p' "{CLI}")"
_repo_root() {{ printf '/reviewed'; }}
_write_psql_shim() {{ :; }}
_migration_db_url() {{ printf 'postgresql://fixture/db'; }}
python3() {{ printf '%s\\n' "$*"; }}
_migrations --apply --dialectic-writers-quiesced
'''
    out = subprocess.run(
        ["bash", "-c", script], capture_output=True, text=True, timeout=30
    )
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip().endswith(
        "--db-url postgresql://fixture/db --apply --dialectic-writers-quiesced"
    )


@pytest.mark.parametrize(
    ("before", "after", "attempted"),
    [("76", "77", "1"), ("77", "78", "1"), ("76", "", "1")],
)
def test_update_refuses_code_rollback_after_frontier_may_advance(
    tmp_path, before, after, attempted
):
    log = tmp_path / "rollback.log"
    script = f'''
eval "$(sed -n '/^_backup_hint()/,/^}}/p;/^_dialectic_frontier_advanced()/,/^}}/p;/^_rollback_code()/,/^}}/p' "{CLI}")"
_compose() {{ printf 'compose %s\\n' "$*" >> "{log}"; }}
git() {{ printf 'git %s\\n' "$*" >> "{log}"; return 0; }}
MIGRATION_SCHEMA_BEFORE="{before}"
MIGRATION_SCHEMA_AFTER="{after}"
MIGRATION_APPLY_ATTEMPTED="{attempted}"
_rollback_code /install v1 current-sha v2
'''
    out = subprocess.run(
        ["bash", "-c", script], capture_output=True, text=True, timeout=30
    )
    assert out.returncode == 1
    calls = log.read_text()
    assert "compose stop governance-mcp lease-plane" in calls
    assert "git " not in calls
    assert "REFUSING automatic code rollback" in out.stderr


def test_update_can_rollback_when_no_protected_frontier_advanced(tmp_path):
    log = tmp_path / "rollback.log"
    script = f'''
eval "$(sed -n '/^_backup_hint()/,/^}}/p;/^_dialectic_frontier_advanced()/,/^}}/p;/^_rollback_code()/,/^}}/p' "{CLI}")"
_compose() {{ printf 'compose %s\\n' "$*" >> "{log}"; return 0; }}
git() {{ printf 'git %s\\n' "$*" >> "{log}"; return 0; }}
MIGRATION_SCHEMA_BEFORE=76
MIGRATION_SCHEMA_AFTER=76
MIGRATION_APPLY_ATTEMPTED=1
_rollback_code /install v1 current-sha v2
'''
    out = subprocess.run(
        ["bash", "-c", script], capture_output=True, text=True, timeout=30
    )
    assert out.returncode == 0, out.stderr
    calls = log.read_text()
    assert "git -C /install checkout --quiet --detach current-sha" in calls
    assert "compose up -d --build --wait" in calls


@pytest.mark.parametrize(
    ("before", "after"),
    [("76", "77"), ("77", "78"), ("76", "")],
)
def test_same_target_migration_failure_keeps_writers_stopped_after_frontier(
    tmp_path, before, after
):
    log = tmp_path / "same-target.log"
    script = f'''
eval "$(sed -n '/^_backup_hint()/,/^}}/p;/^_dialectic_frontier_advanced()/,/^}}/p;/^_recover_same_target_migration_failure()/,/^}}/p' "{CLI}")"
_compose() {{ printf 'compose %s\\n' "$*" >> "{log}"; return 0; }}
MIGRATION_SCHEMA_BEFORE="{before}"
MIGRATION_SCHEMA_AFTER="{after}"
MIGRATION_APPLY_ATTEMPTED=1
_recover_same_target_migration_failure v2
'''
    out = subprocess.run(
        ["bash", "-c", script], capture_output=True, text=True, timeout=30
    )
    assert out.returncode == 1
    calls = log.read_text()
    assert "compose stop governance-mcp lease-plane" in calls
    assert "compose up " not in calls
    assert "REFUSING to restart existing images" in out.stderr


def test_same_target_migration_failure_can_restart_below_frontier(tmp_path):
    log = tmp_path / "same-target.log"
    script = f'''
eval "$(sed -n '/^_backup_hint()/,/^}}/p;/^_dialectic_frontier_advanced()/,/^}}/p;/^_recover_same_target_migration_failure()/,/^}}/p' "{CLI}")"
_compose() {{ printf 'compose %s\\n' "$*" >> "{log}"; return 0; }}
MIGRATION_SCHEMA_BEFORE=76
MIGRATION_SCHEMA_AFTER=76
MIGRATION_APPLY_ATTEMPTED=1
MIGRATION_RUNNING_BEFORE_OK=1
MIGRATION_RUNNING_BEFORE=$'postgres-age\\ngovernance-mcp'
_recover_same_target_migration_failure v2
'''
    out = subprocess.run(
        ["bash", "-c", script], capture_output=True, text=True, timeout=30
    )
    assert out.returncode == 1
    calls = log.read_text()
    assert "compose up -d --no-build --wait postgres-age governance-mcp" in calls
    assert "lease-plane" not in calls
    assert "compose stop " not in calls


def test_same_target_migration_failure_starts_nothing_when_nothing_was_running(tmp_path):
    """#2891 item 2: after a manual checkout to a newer release, a same-target
    migration failure must not start new services that were not running before
    the update."""
    log = tmp_path / "same-target.log"
    script = f'''
eval "$(sed -n '/^_backup_hint()/,/^}}/p;/^_dialectic_frontier_advanced()/,/^}}/p;/^_recover_same_target_migration_failure()/,/^}}/p' "{CLI}")"
_compose() {{ printf 'compose %s\\n' "$*" >> "{log}"; return 0; }}
MIGRATION_SCHEMA_BEFORE=76
MIGRATION_SCHEMA_AFTER=76
MIGRATION_APPLY_ATTEMPTED=1
MIGRATION_RUNNING_BEFORE_OK=1
MIGRATION_RUNNING_BEFORE=""
_recover_same_target_migration_failure v2
'''
    out = subprocess.run(
        ["bash", "-c", script], capture_output=True, text=True, timeout=30
    )
    assert out.returncode == 1
    assert not log.exists()
    assert "No application services were running before the update" in out.stderr


def test_same_target_migration_failure_reports_unknown_pre_state_when_ps_failed(tmp_path):
    """When the initial `compose ps` status query failed, recovery must not
    claim nothing was running or blindly build/start services."""
    log = tmp_path / "same-target.log"
    script = f'''
eval "$(sed -n '/^_backup_hint()/,/^}}/p;/^_dialectic_frontier_advanced()/,/^}}/p;/^_recover_same_target_migration_failure()/,/^}}/p' "{CLI}")"
_compose() {{ printf 'compose %s\\n' "$*" >> "{log}"; return 0; }}
MIGRATION_SCHEMA_BEFORE=76
MIGRATION_SCHEMA_AFTER=76
MIGRATION_APPLY_ATTEMPTED=1
MIGRATION_RUNNING_BEFORE_OK=0
MIGRATION_RUNNING_BEFORE=""
_recover_same_target_migration_failure v2
'''
    out = subprocess.run(
        ["bash", "-c", script], capture_output=True, text=True, timeout=30
    )
    assert out.returncode == 1
    assert not log.exists()
    assert "Could not determine which services were running before the update" in out.stderr


def test_update_hands_over_to_the_target_release_script(tmp_path):
    """#2891 item 1: after checking out the target release, `cmd_update` must
    re-exec the target checkout's `scripts/unitares` so the target release's
    migration and recovery logic runs instead of the old release's already-parsed
    bash functions."""
    env, _ = _fake_bin(tmp_path, launchd=False, compose=True)
    repo, remote = _checkout_on_release(tmp_path)
    env["UNITARES_UPDATE_REMOTE"] = str(remote)

    # Create a v2.0.0 release on the remote whose scripts/unitares records that
    # the new release's copy ran and verifies the re-exec environment guards.
    work = tmp_path / "work_v2"
    subprocess.run(["git", "clone", "-q", str(remote), str(work)], check=True)
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-C", str(work)]
    marker = tmp_path / "reexec_marker.txt"
    (work / "scripts" / "unitares").write_text(
        "#!/usr/bin/env bash\n"
        f'printf "reexec=%s from_label=%s from_sha=%s target_sha=%s args=%s\\n" '
        '"${UNITARES_UPDATE_REEXEC:-}" "${UNITARES_UPDATE_FROM_LABEL:-}" '
        '"${UNITARES_UPDATE_FROM_SHA:-}" "${UNITARES_UPDATE_TARGET_SHA:-}" "$*" > "' + str(marker) + '"\n'
        'echo "v2 target script ran"\n'
    )
    (work / "scripts" / "unitares").chmod(0o755)
    subprocess.run([*git, "add", "-A"], check=True)
    subprocess.run([*git, "commit", "-q", "-m", "v2.0.0"], check=True)
    subprocess.run([*git, "tag", "-a", "v2.0.0", "-m", "v2.0.0"], check=True)
    subprocess.run(["git", "-C", str(work), "push", "-q", "origin", "HEAD:refs/heads/master", "--tags"], check=True)

    v1_sha = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"],
        capture_output=True, text=True, check=True,
    ).stdout.strip()
    v2_sha = subprocess.run(
        ["git", "-C", str(work), "rev-parse", "HEAD"],
        capture_output=True, text=True, check=True,
    ).stdout.strip()

    result = subprocess.run(
        [str(repo / "scripts" / "unitares"), "update", "--to", "v2.0.0", "--yes"],
        env=env, capture_output=True, text=True, timeout=60,
    )
    assert result.returncode == 0, result.stderr
    assert "v2 target script ran" in result.stdout
    recorded = marker.read_text().strip()
    assert "reexec=1" in recorded
    assert "from_label=v1.0.0" in recorded
    assert f"from_sha={v1_sha}" in recorded
    assert f"target_sha={v2_sha}" in recorded
    assert "args=update --to v2.0.0 --yes" in recorded


def test_update_reexec_rolls_back_to_pre_checkout_release_on_migration_failure(tmp_path):
    """When the re-execed target script fails before the protected frontier,
    it rolls back to the pre-checkout release (`UNITARES_UPDATE_FROM_SHA`), not
    the target release it was invoked on."""
    env, log = _fake_bin(tmp_path, launchd=False, compose=True)
    # Teach the fake docker stub to answer schema version queries (below the
    # 77/78 frontier) and pg_dump so _migrate_quiesced reaches apply_migrations.py.
    docker_bin = tmp_path / "bin" / "docker"
    docker_bin.write_text(
        docker_bin.read_text().replace(
            "\nexit 0\n",
            '\ncase "$*" in *"SELECT COALESCE(MAX(version), 0)"*) echo 76; exit 0 ;; '
            '*"pg_dump"*) echo "-- dump"; exit 0 ;; esac\nexit 0\n',
        )
    )
    docker_bin.chmod(0o755)
    repo, remote = _checkout_on_release(tmp_path)
    env["UNITARES_UPDATE_REMOTE"] = str(remote)

    v1_sha = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"],
        capture_output=True, text=True, check=True,
    ).stdout.strip()

    # Create a v2.0.0 tag whose target script emits a handover marker and whose
    # migration fails when applied.
    work = tmp_path / "work_v2_fail"
    subprocess.run(["git", "clone", "-q", str(remote), str(work)], check=True)
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-C", str(work)]
    target_script = (work / "scripts" / "unitares").read_text()
    (work / "scripts" / "unitares").write_text(
        target_script.replace(
            '_migrate_quiesced() {\n',
            '_migrate_quiesced() {\n    echo "v2 target script _migrate_quiesced ran"\n',
            1,
        )
    )
    (work / "scripts" / "dev").mkdir(parents=True, exist_ok=True)
    (work / "scripts" / "dev" / "apply_migrations.py").write_text(
        "import sys\n"
        "if '--apply' in sys.argv:\n"
        "    sys.exit(1)\n"
        "print('1 pending migration')\n"
    )
    subprocess.run([*git, "add", "-A"], check=True)
    subprocess.run([*git, "commit", "-q", "-m", "v2.0.0"], check=True)
    subprocess.run([*git, "tag", "-a", "v2.0.0", "-m", "v2.0.0"], check=True)
    subprocess.run(["git", "-C", str(work), "push", "-q", "origin", "HEAD:refs/heads/master", "--tags"], check=True)

    env["UNITARES_BACKUP_DIR"] = str(tmp_path / "backups")
    result = subprocess.run(
        [str(repo / "scripts" / "unitares"), "update", "--to", "v2.0.0", "--yes"],
        env=env, capture_output=True, text=True, timeout=60,
    )
    assert result.returncode == 1
    assert "v2 target script _migrate_quiesced ran" in result.stdout
    assert result.stdout.count("Installed:") == 1
    assert "Rolling the code back to v1.0.0" in result.stderr
    head_after = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"],
        capture_output=True, text=True, check=True,
    ).stdout.strip()
    assert head_after == v1_sha


def test_update_falls_through_in_process_when_target_script_lacks_reexec_support(tmp_path):
    """When updating to a target whose `scripts/unitares` predates
    `UNITARES_UPDATE_REEXEC`, `cmd_update` must keep its in-process migration
    and rollback path rather than handing over to a script that would treat the
    checkout as already on target."""
    env, _ = _fake_bin(tmp_path, launchd=False, compose=True)
    docker_bin = tmp_path / "bin" / "docker"
    docker_bin.write_text(
        docker_bin.read_text().replace(
            "\nexit 0\n",
            '\ncase "$*" in *"SELECT COALESCE(MAX(version), 0)"*) echo 76; exit 0 ;; '
            '*"pg_dump"*) echo "-- dump"; exit 0 ;; esac\nexit 0\n',
        )
    )
    docker_bin.chmod(0o755)
    repo, remote = _checkout_on_release(tmp_path)
    env["UNITARES_UPDATE_REMOTE"] = str(remote)

    v1_sha = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"],
        capture_output=True, text=True, check=True,
    ).stdout.strip()

    work = tmp_path / "work_legacy_target"
    subprocess.run(["git", "clone", "-q", str(remote), str(work)], check=True)
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-C", str(work)]
    # Target script lacks UNITARES_UPDATE_REEXEC and would exit 99 if executed.
    (work / "scripts" / "unitares").write_text("#!/usr/bin/env bash\nexit 99\n")
    (work / "scripts" / "unitares").chmod(0o755)
    (work / "scripts" / "dev").mkdir(parents=True, exist_ok=True)
    (work / "scripts" / "dev" / "apply_migrations.py").write_text(
        "import sys\n"
        "if '--apply' in sys.argv:\n"
        "    sys.exit(1)\n"
        "print('1 pending migration')\n"
    )
    subprocess.run([*git, "add", "-A"], check=True)
    subprocess.run([*git, "commit", "-q", "-m", "v0.9.0"], check=True)
    subprocess.run([*git, "tag", "-a", "v0.9.0", "-m", "v0.9.0"], check=True)
    subprocess.run(["git", "-C", str(work), "push", "-q", "origin", "--tags"], check=True)

    env["UNITARES_BACKUP_DIR"] = str(tmp_path / "backups")
    result = subprocess.run(
        [str(repo / "scripts" / "unitares"), "update", "--to", "v0.9.0", "--yes"],
        env=env, capture_output=True, text=True, timeout=60,
    )
    assert result.returncode == 1
    assert "Rolling the code back to v1.0.0" in result.stderr
    head_after = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"],
        capture_output=True, text=True, check=True,
    ).stdout.strip()
    assert head_after == v1_sha




@pytest.mark.parametrize(
    ("status", "code", "marker"),
    [("healthy", 0, "✓"), ("moderate", 0, "✓"), ("critical", 1, "✗"), ("", 1, "✗")],
)
def test_update_fails_unless_deep_health_is_acceptable(status, code, marker):
    # _report_health decides update's final exit status from deep health.
    script = f'''
eval "$(sed -n '/^_report_health()/,/^}}/p' "{CLI}")"
_stack_url() {{ printf 'http://stub'; }}
_deep_health_status() {{ printf '%s' "{status}"; }}
_report_health "Updated a → b."
'''
    out = subprocess.run(["bash", "-c", script], capture_output=True, text=True)
    assert out.returncode == code
    assert marker in out.stdout + out.stderr



def test_an_unreachable_remote_is_not_reported_as_a_missing_release(tmp_path):
    env, log = _fake_bin(tmp_path, launchd=False, compose=True)
    env["UNITARES_UPDATE_REMOTE"] = str(tmp_path / "no-such-remote.git")
    result = _cli(env, "update", "--check", "--to", "v1.0.0")
    assert result.returncode == 1
    assert "could not reach" in result.stderr
    assert "has no tag or branch" not in result.stderr


def test_no_variable_runs_into_a_non_ascii_character():
    # bash reads the bytes of a following non-ASCII character (e.g. "…") as part
    # of the variable name, and under `set -u` the script dies. Update's rollback
    # did exactly this on "$current…" until the name was braced.
    import re
    offenders = [
        (CLI.read_text().count("\n", 0, m.start()) + 1, m.group(0))
        for m in re.finditer(r"\$[A-Za-z_][A-Za-z0-9_]*(?=[^\x00-\x7f])", CLI.read_text())
    ]
    assert offenders == [], f"brace these as ${{name}}: {offenders}"



def test_migrations_never_run_when_the_writers_did_not_stop(tmp_path):
    env, log = _fake_bin(tmp_path, launchd=False, compose=True, stop_fails=True)
    repo, remote = _checkout_on_release(tmp_path)
    env["UNITARES_UPDATE_REMOTE"] = str(remote)
    result = subprocess.run([str(repo / "scripts" / "unitares"), "update", "--to", "v1.0.0", "--yes"],
                            env=env, capture_output=True, text=True, timeout=60)
    assert result.returncode == 1
    assert "could not confirm governance-mcp and lease-plane stopped" in result.stderr
    calls = log.read_text()
    assert " exec " not in calls                    # no migration, no backup
    assert "up -d --build --wait postgres-age" not in calls



def test_migrations_never_run_when_the_writer_check_itself_fails(tmp_path):
    # The stop succeeds, but the status query errors: that proves nothing, so
    # nothing may migrate.
    env, log = _fake_bin(tmp_path, launchd=False, compose=True, ps_fails=True)
    repo, remote = _checkout_on_release(tmp_path)
    env["UNITARES_UPDATE_REMOTE"] = str(remote)
    result = subprocess.run([str(repo / "scripts" / "unitares"), "update", "--to", "v1.0.0", "--yes"],
                            env=env, capture_output=True, text=True, timeout=60)
    assert result.returncode == 1
    assert "could not confirm governance-mcp and lease-plane stopped" in result.stderr
    calls = log.read_text()
    assert " exec " not in calls
    assert "up -d --build --wait postgres-age" not in calls



def test_backups_are_private_to_the_operator(tmp_path):
    # Directories the backup creates are 0700 and the dump is 0600, even under
    # a permissive umask.
    backup_dir = tmp_path / "home" / ".unitares" / "backups"
    script = f'''
umask 022
eval "$(sed -n '/^_repo_root()/,/^}}/p;/^_env_value()/,/^}}/p;/^_migration_db_url()/,/^}}/p;/^_backup_db()/,/^}}/p' "{CLI}")"
_compose() {{ echo "-- a dump"; }}
UNITARES_BACKUP_DIR="{backup_dir}" _backup_db v1.0.0
'''
    out = subprocess.run(["bash", "-c", script], capture_output=True, text=True)
    assert out.returncode == 0, out.stderr
    dumps = list(backup_dir.glob("*.sql.gz"))
    assert len(dumps) == 1
    assert oct(dumps[0].stat().st_mode & 0o777) == "0o600"
    assert oct(backup_dir.stat().st_mode & 0o777) == "0o700"
    assert oct(backup_dir.parent.stat().st_mode & 0o777) == "0o700"


def _cli_copy_with_env_file(tmp_path, env_text):
    """A copy of the CLI in a throwaway checkout whose .env holds env_text."""
    repo = tmp_path / "checkout"
    (repo / "scripts").mkdir(parents=True)
    (repo / "scripts" / "unitares").write_text(CLI.read_text())
    (repo / "scripts" / "unitares").chmod(0o755)
    if env_text is not None:
        (repo / ".env").write_text(env_text)
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in ("UNITARES_URL", "GOVERNANCE_HOST_PORT")
    }
    env["UNITARES_TIMEOUT"] = "2"
    return repo / "scripts" / "unitares", env


def _free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def test_every_command_uses_the_env_file_port(tmp_path):
    # `update` already read GOVERNANCE_HOST_PORT from .env; health, diag,
    # status and onboard fell back to 8767 and so reached whatever else held
    # it on exactly the install the override exists for.
    port = _free_port()
    cli, env = _cli_copy_with_env_file(tmp_path, f"GOVERNANCE_HOST_PORT={port}\n")
    result = subprocess.run(
        [str(cli), "diag"], env=env, capture_output=True, text=True, timeout=60
    )
    assert f"UNITARES_URL    : http://localhost:{port}" in result.stdout


def test_an_explicit_url_still_beats_the_env_file(tmp_path):
    named, written = _free_port(), _free_port()
    cli, env = _cli_copy_with_env_file(tmp_path, f"GOVERNANCE_HOST_PORT={written}\n")
    env["UNITARES_URL"] = f"http://127.0.0.1:{named}/mcp/"
    result = subprocess.run(
        [str(cli), "diag"], env=env, capture_output=True, text=True, timeout=60
    )
    assert f"UNITARES_URL    : http://127.0.0.1:{named}" in result.stdout
    assert str(written) not in result.stdout


def test_health_rejects_an_unknown_option(tmp_path):
    cli, env = _cli_copy_with_env_file(tmp_path, None)
    result = subprocess.run(
        [str(cli), "health", "--bogus"], env=env, capture_output=True, text=True, timeout=60
    )
    assert result.returncode == 2
    assert "unknown health option '--bogus' (--deep)" in result.stderr


def test_deep_health_fails_cleanly_when_unreachable(tmp_path):
    # Deep health is the install readiness bar, so an unreachable server must
    # exit non-zero with a plain message, not a traceback.
    port = _free_port()
    cli, env = _cli_copy_with_env_file(tmp_path, f"GOVERNANCE_HOST_PORT={port}\n")
    result = subprocess.run(
        [str(cli), "health", "--deep"], env=env, capture_output=True, text=True, timeout=60
    )
    assert result.returncode == 1
    assert f"could not reach http://localhost:{port}/health/deep" in result.stderr
    assert "Traceback" not in result.stderr


@pytest.mark.parametrize("homebrew, args, expected", [
    (True, ["--psql", "/x/psql", "--agent", "a"], ["--homebrew", "--psql", "/x/psql", "--agent", "a"]),
    (True, ["--psql=/x/psql"], ["--homebrew", "--psql=/x/psql"]),
    (True, ["--dsn", "postgresql://h/db"], ["--dsn", "postgresql://h/db"]),
    (True, ["--agent", "a"], ["--homebrew", "--agent", "a"]),
    (False, ["--psql", "/x/psql"], ["--psql", "/x/psql"]),
    (False, ["--dsn=postgresql://h/db", "--psql", "/x/psql"], ["--dsn=postgresql://h/db", "--psql", "/x/psql"]),
])
def test_export_keeps_homebrew_when_only_the_client_is_overridden(tmp_path, homebrew, args, expected):
    """--psql swaps the client only; on Homebrew the DSN still comes from native.env."""
    record = tmp_path / "argv.json"
    script = f'''
eval "$(sed -n '/^cmd_export()/,/^}}/p' "{CLI}")"
_repo_root() {{ echo /repo; }}
_is_homebrew_package() {{ {"true" if homebrew else "false"}; }}
python3() {{ command python3 -c 'import json,sys; json.dump(sys.argv[2:], open(sys.argv[1], "w"))' "{record}" "$@"; }}
cmd_export "$@"
'''
    subprocess.run(["bash", "-c", script, "bash", *args], check=True, timeout=30)
    argv = json.loads(record.read_text())
    assert argv[0] == "/repo/scripts/ops/export_record.py"
    assert argv[1:] == expected


_REDIS_HELPER_SED = (
    "/^_env_value()/,/^}/p;"
    "/^_recover_same_target_migration_failure()/,/^}/p;"
    "/^_rollback_code()/,/^}/p;"
    "/^_redis_is_opted_in()/,/^}/p;"
    "/^_session_mirror_apply_disabled()/,/^}/p;"
    "/^_legacy_redis_pending_prune_file()/,/^}/p;"
    "/^_legacy_redis_retired_stamp_file()/,/^}/p;"
    "/^_pg_primary_reconciled_stamp_file()/,/^}/p;"
    "/^_mark_legacy_redis_cutover_started()/,/^}/p;"
    "/^_build_and_start_updated_stack()/,/^}/p;"
    "/^_refuse_legacy_redis_rollback()/,/^}/p;"
    "/^_cleanup_legacy_redis_cutover_state()/,/^}/p;"
    "/^_redis_storage_fingerprint()/,/^}/p;"
    "/^_write_legacy_redis_retired_stamp()/,/^}/p;"
    "/^_write_pg_primary_reconciled_stamp()/,/^}/p;"
    "/^_verify_no_lingering_redis_storage()/,/^}/p;"
    "/^_prune_pending_legacy_redis_file()/,/^}/p;"
    "/^_revert_legacy_redis_migration()/,/^}/p;"
    "/^_migrate_legacy_redis_state()/,/^}/p;"
    "/^_finalize_legacy_redis_cutover()/,/^}/p"
)


_DEFAULT_MCP_ENV_CFG = json.dumps(
    {
        "services": {
            "governance-mcp": {
                "environment": {
                    "REDIS_ENABLED": "",
                    "REDIS_URL": "",
                    "REDIS_SENTINEL_HOSTS": "",
                    "UNITARES_SESSION_MIRROR_APPLY": "",
                }
            }
        }
    },
    separators=(",", ":"),
)


def test_migrate_legacy_redis_state_two_phase_cutover_and_rollback_safety(tmp_path):
    """Two-phase ACID cutover:
    - Phase 1 copies keys WITHOUT --delete-migrated and WITHOUT stopping redis.
    - Rollback after Phase 1 reverts ONLY written_pg_keys via --revert-pg-keys-file -
      while leaving Redis keys untouched and NOT creating a durable pending-prune file.
    - Phase 2 after stack up prunes ONLY staged keys via --delete-keys-file -,
      deletes the durable pending-prune file on success, and stops redis."""
    repo = tmp_path / "repo"
    state_dir = tmp_path / "state"
    (repo / "scripts" / "migration").mkdir(parents=True)
    (repo / "scripts" / "migration" / "migrate_redis_to_postgres.py").write_text("# stub\n")
    (repo / ".env").write_text("POSTGRES_DB=governance\nCOMPOSE_PROJECT_NAME=unitares_test\n")
    log = tmp_path / "compose.log"
    stdin_capture = tmp_path / "pruned_keys.json"

    # Case 1: Full two-phase success (Phase 1 -> stack up -> Phase 2 prune + stop)
    script = f'''
export UNITARES_STATE_DIR="{state_dir}"
eval "$(sed -n '{_REDIS_HELPER_SED}' "{CLI}")"
_repo_root() {{ echo "{repo}"; }}
_compose() {{
    printf '%s\\n' "$*" >> "{log}"
    case "$*" in
        "config --format json") printf '%s\\n' '{_DEFAULT_MCP_ENV_CFG}'; return 0 ;;
        "--profile redis ps -a --services") printf 'postgres-age\\nredis\\n'; return 0 ;;
        "--profile redis ps --status running --services") printf 'postgres-age\\n'; return 0 ;;
        "--profile redis start redis") return 0 ;;
        *--delete-keys-file*) cat > "{stdin_capture}"; echo "Legacy Redis prune (applied): 2/2 key(s) removed from Redis"; return 0 ;;
        run*migrate_redis_to_postgres.py*)
            printf '{{"total_scanned":2,"total_migrated":2,"processed_redis_keys":["unitares:oauth:rt:1","session:s1"],"written_pg_keys":{{"oauth_state":["rt:1"],"session_bindings":["s1"],"onboard_pins":[],"identity_anchors":[]}}}}\\n'
            return 0 ;;
        "--profile redis stop redis") return 0 ;;
    esac
    return 0
}}
unset REDIS_URL REDIS_ENABLED REDIS_SENTINEL_HOSTS
_migrate_legacy_redis_state
echo "AFTER_PHASE1_PENDING=$LEGACY_REDIS_PENDING_CUTOVER"
echo "AFTER_PHASE1_FILE=$LEGACY_REDIS_KEYS_FILE"
echo "AFTER_PHASE1_DURABLE_EXISTS=$([ -f "{state_dir}/pending-redis-prune-unitares_test.json" ] && echo yes || echo no)"
if grep -q "stop redis\\|--delete-migrated\\|--delete-keys-file" "{log}"; then
    echo "PHASE1_PREMATURE_MUTATION" >&2
    exit 99
fi
_finalize_legacy_redis_cutover
echo "AFTER_PHASE2_PENDING=$LEGACY_REDIS_PENDING_CUTOVER"
'''
    out = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    assert "2/2 key(s) migrated, 2 key(s) staged for post-cutover prune" in out.stdout
    assert "AFTER_PHASE1_PENDING=1" in out.stdout
    assert "AFTER_PHASE1_DURABLE_EXISTS=yes" in out.stdout
    assert "AFTER_PHASE2_PENDING=0" in out.stdout
    calls = log.read_text().splitlines()
    assert "--profile redis start redis" in calls
    assert any(
        "migrate_redis_to_postgres.py" in line
        and "--redis-url redis://redis:6379/0" in line
        and "--json" in line
        and "--delete-migrated" not in line
        for line in calls
    )
    assert any("--delete-keys-file -" in line for line in calls)
    assert "--profile redis stop redis" in calls
    prune_idx = next(i for i, line in enumerate(calls) if "--delete-keys-file -" in line)
    stop_idx = calls.index("--profile redis stop redis")
    assert prune_idx < stop_idx
    if "--profile redis config --format json" in calls:
        assert stop_idx < calls.index("--profile redis config --format json")
    captured = json.loads(stdin_capture.read_text())
    assert captured["processed_redis_keys"] == ["unitares:oauth:rt:1", "session:s1"]
    assert not (state_dir / "pending-redis-prune-unitares_test.json").exists()

    # Case 2: Rollback path (Phase 1 writes durable journal BEFORE compose up;
    # if 'compose up' fails -> _revert_legacy_redis_migration reverts ONLY
    # written_pg_keys in PG and removes the durable journal, while Redis keys
    # stay untouched and redis is NOT stopped).
    rb_log = tmp_path / "compose_rb.log"
    rb_stdin = tmp_path / "reverted_pg.json"
    rb_script = f'''
export UNITARES_STATE_DIR="{state_dir}"
eval "$(sed -n '{_REDIS_HELPER_SED}' "{CLI}")"
_repo_root() {{ echo "{repo}"; }}
_compose() {{
    printf '%s\\n' "$*" >> "{rb_log}"
    case "$*" in
        "config --format json") printf '%s\\n' '{_DEFAULT_MCP_ENV_CFG}'; return 0 ;;
        "--profile redis ps -a --services") printf 'redis\\n'; return 0 ;;
        "--profile redis ps --status running --services") printf 'redis\\n'; return 0 ;;
        *--revert-pg-keys-file*) cat > "{rb_stdin}"; echo "Legacy PostgreSQL revert (applied): 2/2 row(s) removed"; return 0 ;;
        run*migrate_redis_to_postgres.py*)
            printf '{{"total_scanned":2,"total_migrated":2,"processed_redis_keys":["unitares:oauth:rt:keep","unitares:host_cooldown:codex:host-adapter"],"written_pg_keys":{{"oauth_state":["rt:keep"],"session_bindings":[],"onboard_pins":[],"identity_anchors":[],"provider_cooldowns":["codex:host-adapter"]}}}}\\n'
            return 0 ;;
    esac
    return 0
}}
unset REDIS_URL REDIS_ENABLED REDIS_SENTINEL_HOSTS
_migrate_legacy_redis_state
staged="$LEGACY_REDIS_KEYS_FILE"
echo "DURABLE_BEFORE_UP=$([ -f "{state_dir}/pending-redis-prune-unitares_test.json" ] && echo yes || echo no)"
_revert_legacy_redis_migration
echo "STAGED_CLEANED=$([ -e "$staged" ] && echo no || echo yes)"
'''
    rb = subprocess.run(["bash", "-c", rb_script], capture_output=True, text=True, timeout=30)
    assert rb.returncode == 0, rb.stderr
    assert "DURABLE_BEFORE_UP=yes" in rb.stdout
    assert "STAGED_CLEANED=yes" in rb.stdout
    rb_text = rb_log.read_text()
    assert "--revert-pg-keys-file -" in rb_text
    assert "--delete-migrated" not in rb_text
    assert "--delete-keys-file" not in rb_text
    assert "--profile redis stop redis" not in rb_text
    reverted_payload = json.loads(rb_stdin.read_text())["written_pg_keys"]
    assert reverted_payload["oauth_state"] == ["rt:keep"]
    assert reverted_payload["provider_cooldowns"] == ["codex:host-adapter"]
    assert not (state_dir / "pending-redis-prune-unitares_test.json").exists()


def test_migrate_legacy_redis_streams_large_report_and_checks_compose_ps_rc(tmp_path):
    """Claude #1 + Codex #2:
    - A >200 KiB JSON report (2,500 keys) must stream cleanly through a file
      without hitting Linux's 128 KiB MAX_ARG_STRLEN env-var limit.
    - A failing 'docker compose ps -a --services' during pending prune MUST fail
      closed and retain the durable pending-prune file instead of deleting it."""
    repo = tmp_path / "repo"
    state_dir = tmp_path / "state"
    (repo / "scripts" / "migration").mkdir(parents=True)
    (repo / "scripts" / "migration" / "migrate_redis_to_postgres.py").write_text("# stub\n")
    (repo / ".env").write_text("POSTGRES_DB=governance\nCOMPOSE_PROJECT_NAME=unitares_big\n")

    big_keys = [f"session:agent-{i:06d}-{'x' * 48}" for i in range(2500)]
    big_pg = [k[len("session:"):] for k in big_keys]
    big_report = tmp_path / "big_report.json"
    big_payload = json.dumps(
        {
            "total_scanned": len(big_keys),
            "total_migrated": len(big_keys),
            "processed_redis_keys": big_keys,
            "written_pg_keys": {
                "oauth_state": [],
                "session_bindings": big_pg,
                "onboard_pins": [],
                "identity_anchors": [],
            },
        },
        separators=(",", ":"),
    )
    assert len(big_payload) > 200_000
    big_report.write_text(big_payload + "\n", encoding="utf-8")

    pending_file = state_dir / "pending-redis-prune-unitares_big.json"
    big_script = f'''
export UNITARES_STATE_DIR="{state_dir}"
eval "$(sed -n '{_REDIS_HELPER_SED}' "{CLI}")"
_repo_root() {{ echo "{repo}"; }}
_compose() {{
    case "$*" in
        "config --format json") printf '%s\\n' '{_DEFAULT_MCP_ENV_CFG}'; return 0 ;;
        "--profile redis ps -a --services") printf 'redis\\n'; return 0 ;;
        "--profile redis ps --status running --services") printf 'redis\\n'; return 0 ;;
        run*migrate_redis_to_postgres.py*) cat "{big_report}"; return 0 ;;
    esac
    return 0
}}
unset REDIS_URL REDIS_ENABLED REDIS_SENTINEL_HOSTS
_migrate_legacy_redis_state
'''
    out = subprocess.run(["bash", "-c", big_script], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    assert "2500/2500 key(s) migrated, 2500 key(s) staged" in out.stdout
    assert pending_file.is_file()
    persisted = json.loads(pending_file.read_text())
    assert len(persisted["processed_redis_keys"]) == 2500
    assert len(persisted["written_pg_keys"]["session_bindings"]) == 2500

    # Codex #2: failing `compose ps -a --services` MUST NOT delete pending_file!
    ps_fail_script = f'''
export UNITARES_STATE_DIR="{state_dir}"
eval "$(sed -n '{_REDIS_HELPER_SED}' "{CLI}")"
_repo_root() {{ echo "{repo}"; }}
_compose() {{
    case "$*" in
        "--profile redis ps -a --services") echo "Cannot connect to Docker daemon" >&2; return 1 ;;
    esac
    return 0
}}
unset REDIS_URL REDIS_ENABLED REDIS_SENTINEL_HOSTS
_prune_pending_legacy_redis_file "{pending_file}"
'''
    ps_fail = subprocess.run(["bash", "-c", ps_fail_script], capture_output=True, text=True, timeout=30)
    assert ps_fail.returncode == 1
    assert "could not query Docker Compose services" in ps_fail.stderr
    assert pending_file.is_file(), "transient compose ps error MUST NOT delete durable pending-prune file"


def test_rollback_blocked_on_failed_revert_unparseable_postcommit_and_preflight_state_dir(tmp_path):
    """Round-6 Codex #1 & #2:
    1. When compose up fails AND _revert_legacy_redis_migration fails, automatic
       _rollback_code MUST be refused (writers stopped, durable journal retained,
       old Redis release NOT restarted).
    2. Unwritable UNITARES_STATE_DIR fails BEFORE migrate_redis_to_postgres.py
       ever runs (PG untouched, LEGACY_REDIS_ROLLBACK_BLOCKED=0, rollback safe).
    3. Unparseable JSON after migrate_redis_to_postgres.py exits 0 (PG committed)
       sets LEGACY_REDIS_ROLLBACK_BLOCKED=1, retains raw output, and causes
       _rollback_code to refuse restarting the old release."""
    repo = tmp_path / "repo"
    (repo / "scripts" / "migration").mkdir(parents=True)
    (repo / "scripts" / "migration" / "migrate_redis_to_postgres.py").write_text("# stub\n")
    (repo / ".env").write_text("POSTGRES_DB=governance\nCOMPOSE_PROJECT_NAME=unitares_r6\n")

    # 1. Revert failure blocks rollback, stops writers, retains durable journal.
    s1_state = tmp_path / "state_revfail"
    s1_log = tmp_path / "revfail.log"
    s1_journal = s1_state / "pending-redis-prune-unitares_r6.json"
    s1 = f'''
export UNITARES_STATE_DIR="{s1_state}"
eval "$(sed -n '{_REDIS_HELPER_SED}' "{CLI}")"
_repo_root() {{ echo "{repo}"; }}
_dialectic_frontier_advanced() {{ return 1; }}
_backup_hint() {{ :; }}
git() {{ printf 'GIT_CALLED:%s\\n' "$*" >> "{s1_log}"; return 0; }}
_compose() {{
    printf '%s\\n' "$*" >> "{s1_log}"
    case "$*" in
        "config --format json") printf '%s\\n' '{_DEFAULT_MCP_ENV_CFG}'; return 0 ;;
        "--profile redis ps -a --services") printf 'redis\\n'; return 0 ;;
        "--profile redis ps --status running --services") printf 'redis\\n'; return 0 ;;
        *--revert-pg-keys-file*) echo "pg unreachable" >&2; return 1 ;;
        run*migrate_redis_to_postgres.py*)
            printf '{{"total_scanned":1,"total_migrated":1,"processed_redis_keys":["unitares:oauth:rt:1"],"written_pg_keys":{{"oauth_state":["rt:1"],"session_bindings":[],"onboard_pins":[],"identity_anchors":[]}}}}\\n'
            return 0 ;;
    esac
    return 0
}}
unset REDIS_URL REDIS_ENABLED REDIS_SENTINEL_HOSTS
_migrate_legacy_redis_state
if ! _revert_legacy_redis_migration; then
    echo "REVERT_FAILED_BLOCKED=$LEGACY_REDIS_ROLLBACK_BLOCKED"
    _rollback_code "{repo}" "v5.2.0" "deadbeef" "v5.3.0" || true
fi
'''
    r1 = subprocess.run(["bash", "-c", s1], capture_output=True, text=True, timeout=30)
    assert r1.returncode == 0, r1.stderr
    assert "REVERT_FAILED_BLOCKED=1" in r1.stdout
    assert "REFUSING automatic code rollback" in r1.stderr
    assert s1_journal.is_file(), "durable journal must stay on disk when PG revert fails"
    log1 = s1_log.read_text()
    assert "GIT_CALLED:" not in log1, "old release must NOT be checked out when PG revert fails"
    assert "stop governance-mcp lease-plane" in log1

    # 2. Unwritable UNITARES_STATE_DIR fails BEFORE migrate_redis_to_postgres.py ever runs!
    blocked_parent = tmp_path / "blocked_state_parent"
    blocked_parent.write_text("regular file, not a directory\n")
    s2_log = tmp_path / "unwritable.log"
    s2 = f'''
export UNITARES_STATE_DIR="{blocked_parent}/nested"
eval "$(sed -n '{_REDIS_HELPER_SED}' "{CLI}")"
_repo_root() {{ echo "{repo}"; }}
_compose() {{
    printf '%s\\n' "$*" >> "{s2_log}"
    case "$*" in
        "config --format json") printf '%s\\n' '{_DEFAULT_MCP_ENV_CFG}'; return 0 ;;
        "--profile redis ps -a --services") printf 'redis\\n'; return 0 ;;
        "--profile redis ps --status running --services") printf 'redis\\n'; return 0 ;;
    esac
    return 0
}}
unset REDIS_URL REDIS_ENABLED REDIS_SENTINEL_HOSTS
_migrate_legacy_redis_state
rc=$?
echo "RC=$rc PG_COMMITTED=$LEGACY_REDIS_PG_COMMITTED ROLLBACK_BLOCKED=$LEGACY_REDIS_ROLLBACK_BLOCKED"
'''
    r2 = subprocess.run(["bash", "-c", s2], capture_output=True, text=True, timeout=30)
    assert "RC=1 PG_COMMITTED=0 ROLLBACK_BLOCKED=0" in r2.stdout
    assert "cannot create or secure legacy Redis cutover state directory" in r2.stderr
    assert "migrate_redis_to_postgres.py" not in s2_log.read_text()

    # 3. Unparseable JSON after migrate_redis_to_postgres.py exits 0 (PG committed)
    # sets LEGACY_REDIS_ROLLBACK_BLOCKED=1, retains raw output, and blocks _rollback_code!
    s3_state = tmp_path / "state_badjson"
    s3_log = tmp_path / "badjson.log"
    s3 = f'''
export UNITARES_STATE_DIR="{s3_state}"
eval "$(sed -n '{_REDIS_HELPER_SED}' "{CLI}")"
_repo_root() {{ echo "{repo}"; }}
_dialectic_frontier_advanced() {{ return 1; }}
_backup_hint() {{ :; }}
git() {{ printf 'GIT_CALLED:%s\\n' "$*" >> "{s3_log}"; return 0; }}
_compose() {{
    printf '%s\\n' "$*" >> "{s3_log}"
    case "$*" in
        "config --format json") printf '%s\\n' '{_DEFAULT_MCP_ENV_CFG}'; return 0 ;;
        "--profile redis ps -a --services") printf 'redis\\n'; return 0 ;;
        "--profile redis ps --status running --services") printf 'redis\\n'; return 0 ;;
        run*migrate_redis_to_postgres.py*) printf 'not-json-output\\n'; return 0 ;;
    esac
    return 0
}}
unset REDIS_URL REDIS_ENABLED REDIS_SENTINEL_HOSTS
_migrate_legacy_redis_state
rc=$?
echo "RC=$rc PG_COMMITTED=$LEGACY_REDIS_PG_COMMITTED ROLLBACK_BLOCKED=$LEGACY_REDIS_ROLLBACK_BLOCKED"
_rollback_code "{repo}" "v5.2.0" "deadbeef" "v5.3.0" || true
'''
    r3 = subprocess.run(["bash", "-c", s3], capture_output=True, text=True, timeout=30)
    assert "RC=1 PG_COMMITTED=1 ROLLBACK_BLOCKED=1" in r3.stdout
    assert "blocking automatic rollback" in r3.stderr
    assert "REFUSING automatic code rollback" in r3.stderr
    log3 = s3_log.read_text()
    assert "GIT_CALLED:" not in log3
    assert "stop governance-mcp lease-plane" in log3
    retained = list(s3_state.glob(".redis-mig-out.*"))
    assert len(retained) == 1 and "not-json-output" in retained[0].read_text()


def test_point_of_no_return_blocks_pg_revert_and_rollback_once_compose_up_starts(tmp_path):
    """Round-8 Codex #1: once _mark_legacy_redis_cutover_started runs right
    before 'compose up', a subsequent 'compose up' failure MUST NOT revert PG
    writes (preserving any post-start OAuth revocations/rotations), MUST NOT
    roll back to the old Redis-backed release, MUST stop writers, and MUST keep
    the durable pending-prune journal on disk for forward recovery."""
    repo = tmp_path / "repo"
    state_dir = tmp_path / "state_ponr"
    (repo / "scripts" / "migration").mkdir(parents=True)
    (repo / "scripts" / "migration" / "migrate_redis_to_postgres.py").write_text("# stub\n")
    (repo / ".env").write_text("POSTGRES_DB=governance\nCOMPOSE_PROJECT_NAME=unitares_ponr\n")
    log = tmp_path / "ponr.log"
    journal = state_dir / "pending-redis-prune-unitares_ponr.json"

    script = f'''
export UNITARES_STATE_DIR="{state_dir}"
eval "$(sed -n '{_REDIS_HELPER_SED}' "{CLI}")"
_repo_root() {{ echo "{repo}"; }}
_dialectic_frontier_advanced() {{ return 1; }}
_backup_hint() {{ :; }}
git() {{ printf 'GIT_CALLED:%s\\n' "$*" >> "{log}"; return 0; }}
_compose() {{
    printf '%s\\n' "$*" >> "{log}"
    case "$*" in
        "config --format json") printf '%s\\n' '{_DEFAULT_MCP_ENV_CFG}'; return 0 ;;
        "--profile redis ps -a --services") printf 'redis\\n'; return 0 ;;
        "--profile redis ps --status running --services") printf 'redis\\n'; return 0 ;;
        run*migrate_redis_to_postgres.py*)
            printf '{{"total_scanned":1,"total_migrated":1,"processed_redis_keys":["unitares:oauth:rt:1"],"written_pg_keys":{{"oauth_state":["rt:1"],"session_bindings":[],"onboard_pins":[],"identity_anchors":[]}}}}\\n'
            return 0 ;;
        "up -d --build --wait") return 1 ;;
    esac
    return 0
}}
unset REDIS_URL REDIS_ENABLED REDIS_SENTINEL_HOSTS
_migrate_legacy_redis_state
echo "BEFORE_FENCE_BLOCKED=$LEGACY_REDIS_ROLLBACK_BLOCKED"
_mark_legacy_redis_cutover_started
echo "AFTER_FENCE_BLOCKED=$LEGACY_REDIS_ROLLBACK_BLOCKED"
if ! _compose up -d --build --wait; then
    # Even a direct _revert_legacy_redis_migration call must refuse after the fence!
    if _revert_legacy_redis_migration; then
        echo "UNEXPECTED_REVERT_ALLOWED" >&2
        exit 99
    fi
    _refuse_legacy_redis_rollback "v5.3.0" || true
    _rollback_code "{repo}" "v5.2.0" "deadbeef" "v5.3.0" || true
fi
'''
    out = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    assert "BEFORE_FENCE_BLOCKED=0" in out.stdout
    assert "AFTER_FENCE_BLOCKED=1" in out.stdout
    assert "refusing to revert Phase-1 PostgreSQL rows after cutover point of no return" in out.stderr
    assert "REFUSING automatic code rollback" in out.stderr
    assert journal.is_file(), "durable pending-prune journal must stay on disk for forward recovery"
    log_text = log.read_text()
    assert "--revert-pg-keys-file" not in log_text, "PG rows must NOT be reverted once compose up started"
    assert "GIT_CALLED:" not in log_text, "old Redis-backed release must NOT be checked out"
    assert "stop governance-mcp lease-plane" in log_text


def test_exported_empty_env_var_overrides_dot_env_for_redis_cutover(tmp_path):
    """Round-8 Codex #2: exporting REDIS_URL='' in the invoking shell overrides
    REDIS_URL=redis://redis:6379/0 in .env (matching Docker Compose), so
    _redis_is_opted_in returns false and legacy Redis migration runs."""
    repo = tmp_path / "repo"
    state_dir = tmp_path / "state_empty_override"
    (repo / "scripts" / "migration").mkdir(parents=True)
    (repo / "scripts" / "migration" / "migrate_redis_to_postgres.py").write_text("# stub\n")
    (repo / ".env").write_text(
        "POSTGRES_DB=governance\n"
        "POSTGRES_USER=custom_env_user\n"
        "REDIS_URL=redis://redis:6379/0\n"
        "COMPOSE_PROJECT_NAME=unitares_empty\n"
    )
    log = tmp_path / "empty_override.log"

    script = f'''
export UNITARES_STATE_DIR="{state_dir}"
export REDIS_URL=""
export POSTGRES_USER=""
unset REDIS_ENABLED REDIS_SENTINEL_HOSTS
eval "$(sed -n '{_REDIS_HELPER_SED}' "{CLI}")"
_repo_root() {{ echo "{repo}"; }}
_compose() {{
    printf '%s\\n' "$*" >> "{log}"
    case "$*" in
        "config --format json") printf '%s\\n' '{_DEFAULT_MCP_ENV_CFG}'; return 0 ;;
        "--profile redis ps -a --services") printf 'redis\\n'; return 0 ;;
        "--profile redis ps --status running --services") printf 'redis\\n'; return 0 ;;
        run*migrate_redis_to_postgres.py*)
            printf '{{"total_scanned":1,"total_migrated":1,"processed_redis_keys":["session:s1"],"written_pg_keys":{{"oauth_state":[],"session_bindings":["s1"],"onboard_pins":[],"identity_anchors":[]}}}}\\n'
            return 0 ;;
    esac
    return 0
}}
echo "RESOLVED_URL=$(_env_value REDIS_URL "")"
echo "RESOLVED_PGUSER=$(_env_value POSTGRES_USER postgres)"
_migrate_legacy_redis_state
'''
    out = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    assert "RESOLVED_URL=\n" in out.stdout
    assert "RESOLVED_PGUSER=postgres\n" in out.stdout
    assert "1/1 key(s) migrated" in out.stdout
    assert "migrate_redis_to_postgres.py" in log.read_text()


@pytest.mark.parametrize(
    "bad_content",
    [
        "{truncated-json",
        "{}",
        "[123]",
        '{"processed_redis_keys": [123]}',
        '{"processed_redis_keys": [""]}',
        "",
    ],
    ids=["truncated", "empty_obj", "int_list", "obj_int_list", "empty_str_key", "empty_file"],
)
def test_corrupt_or_malformed_pending_prune_journal_fails_closed_and_is_preserved(tmp_path, bad_content):
    """Round-9 Codex #1: corrupt, truncated, or schema-invalid pending-prune
    journal MUST abort non-zero, preserve the journal file untouched, and NEVER
    delete it or run Phase-1 import."""
    repo = tmp_path / "repo"
    state_dir = tmp_path / "state"
    state_dir.mkdir(parents=True)
    (repo / "scripts" / "migration").mkdir(parents=True)
    (repo / "scripts" / "migration" / "migrate_redis_to_postgres.py").write_text("# stub\n")
    (repo / ".env").write_text("POSTGRES_DB=governance\nCOMPOSE_PROJECT_NAME=unitares_corrupt\n")

    pending_file = state_dir / "pending-redis-prune-unitares_corrupt.json"
    pending_file.write_text(bad_content, encoding="utf-8")
    log = tmp_path / "corrupt.log"

    script = f'''
export UNITARES_STATE_DIR="{state_dir}"
unset REDIS_URL REDIS_ENABLED REDIS_SENTINEL_HOSTS
eval "$(sed -n '{_REDIS_HELPER_SED}' "{CLI}")"
_repo_root() {{ echo "{repo}"; }}
_compose() {{
    printf '%s\\n' "$*" >> "{log}"
    case "$*" in
        "--profile redis ps -a --services") printf 'redis\\n'; return 0 ;;
        "--profile redis ps --status running --services") printf 'redis\\n'; return 0 ;;
    esac
    return 0
}}
_migrate_legacy_redis_state
'''
    out = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=30)
    assert out.returncode == 1
    assert "could not parse or validate pending-prune journal" in out.stderr
    assert pending_file.is_file(), "corrupt/malformed journal must NEVER be deleted"
    assert pending_file.read_text(encoding="utf-8") == bad_content
    assert not log.exists(), "corrupt journal must fail closed before invoking docker compose"

    # Also verify _revert_legacy_redis_migration fails closed on malformed journal
    # (preserving the file and setting LEGACY_REDIS_ROLLBACK_BLOCKED=1).
    rev_script = f'''
export UNITARES_STATE_DIR="{state_dir}"
eval "$(sed -n '{_REDIS_HELPER_SED}' "{CLI}")"
_repo_root() {{ echo "{repo}"; }}
LEGACY_REDIS_PENDING_CUTOVER=1
LEGACY_REDIS_ROLLBACK_BLOCKED=0
LEGACY_REDIS_KEYS_FILE="{pending_file}"
_revert_legacy_redis_migration
rc=$?
echo "REV_RC=$rc BLOCKED=$LEGACY_REDIS_ROLLBACK_BLOCKED"
'''
    rev = subprocess.run(["bash", "-c", rev_script], capture_output=True, text=True, timeout=30)
    assert "REV_RC=1 BLOCKED=1" in rev.stdout
    assert "could not parse or validate cutover journal" in rev.stderr
    assert pending_file.is_file()
    assert pending_file.read_text(encoding="utf-8") == bad_content


def test_absent_redis_container_checks_lingering_volumes_before_clearing_journal(tmp_path):
    """Round-10 Codex #2: when the redis container is absent from `compose ps -a`:
    (a) if a configured redis named volume still exists, fail closed, preserve
        the pending-prune journal untouched, and report volume + remediation;
    (b) if the configured named volume is confirmed absent ('No such volume'),
        remove the pending-prune journal and succeed;
    (c) if `compose --profile redis config --format json` fails (or docker
        volume inspect fails with a non-missing error), fail closed and preserve
        the journal untouched."""
    repo = tmp_path / "repo"
    state_dir = tmp_path / "state"
    state_dir.mkdir(parents=True)
    (repo / "scripts" / "migration").mkdir(parents=True)
    (repo / "scripts" / "migration" / "migrate_redis_to_postgres.py").write_text("# stub\n")
    (repo / ".env").write_text("POSTGRES_DB=governance\nCOMPOSE_PROJECT_NAME=unitares_vol\n")

    journal_payload = json.dumps(
        {
            "processed_redis_keys": ["unitares:oauth:rt:revoked"],
            "written_pg_keys": {"oauth_state": ["rt:revoked"], "session_bindings": [], "onboard_pins": [], "identity_anchors": []},
        },
        separators=(",", ":"),
    )
    compose_cfg = json.dumps(
        {
            "name": "unitares_vol",
            "services": {
                "redis": {
                    "volumes": [{"type": "volume", "source": "redis-data", "target": "/data"}]
                }
            },
            "volumes": {"redis-data": {"name": "unitares_vol_redis-data"}},
        },
        separators=(",", ":"),
    )
    pending_file = state_dir / "pending-redis-prune-unitares_vol.json"

    # (a) Container absent, volume STILL exists -> fail closed & preserve journal!
    pending_file.write_text(journal_payload, encoding="utf-8")
    s_exists = f'''
export UNITARES_STATE_DIR="{state_dir}"
eval "$(sed -n '{_REDIS_HELPER_SED}' "{CLI}")"
_repo_root() {{ echo "{repo}"; }}
_compose() {{
    case "$*" in
        "--profile redis ps -a --services") printf 'postgres-age\\ngovernance-mcp\\n'; return 0 ;;
        "--profile redis config --format json") printf '%s\\n' '{compose_cfg}'; return 0 ;;
    esac
    return 0
}}
docker() {{
    if [ "$1" = "volume" ] && [ "$2" = "inspect" ] && [ "$3" = "unitares_vol_redis-data" ]; then
        echo "[{{}}]"
        return 0
    fi
    return 1
}}
_prune_pending_legacy_redis_file "{pending_file}"
'''
    r_exists = subprocess.run(["bash", "-c", s_exists], capture_output=True, text=True, timeout=30)
    assert r_exists.returncode == 1
    assert "unitares_vol_redis-data" in r_exists.stderr
    assert "docker compose --profile redis up -d redis" in r_exists.stderr
    assert "docker volume rm" in r_exists.stderr
    assert pending_file.is_file(), "journal must be preserved when redis volume still exists"
    assert pending_file.read_text(encoding="utf-8") == journal_payload

    # (b) Container absent, volume confirmed absent ('No such volume') -> remove journal & succeed!
    s_gone = f'''
export UNITARES_STATE_DIR="{state_dir}"
eval "$(sed -n '{_REDIS_HELPER_SED}' "{CLI}")"
_repo_root() {{ echo "{repo}"; }}
_compose() {{
    case "$*" in
        "--profile redis ps -a --services") printf 'postgres-age\\ngovernance-mcp\\n'; return 0 ;;
        "--profile redis config --format json") printf '%s\\n' '{compose_cfg}'; return 0 ;;
    esac
    return 0
}}
docker() {{
    if [ "$1" = "volume" ] && [ "$2" = "inspect" ]; then
        echo "Error: No such volume: $3" >&2
        return 1
    fi
    return 1
}}
_prune_pending_legacy_redis_file "{pending_file}"
'''
    r_gone = subprocess.run(["bash", "-c", s_gone], capture_output=True, text=True, timeout=30)
    assert r_gone.returncode == 0, r_gone.stderr
    assert not pending_file.exists(), "journal should be removed once container AND volume are confirmed absent"

    # (c) Container absent, `compose config --format json` fails -> fail closed & preserve journal!
    pending_file.write_text(journal_payload, encoding="utf-8")
    s_cfg_fail = f'''
export UNITARES_STATE_DIR="{state_dir}"
eval "$(sed -n '{_REDIS_HELPER_SED}' "{CLI}")"
_repo_root() {{ echo "{repo}"; }}
_compose() {{
    case "$*" in
        "--profile redis ps -a --services") printf 'postgres-age\\n'; return 0 ;;
        "--profile redis config --format json") echo "compose error" >&2; return 1 ;;
    esac
    return 0
}}
_prune_pending_legacy_redis_file "{pending_file}"
'''
    r_cfg_fail = subprocess.run(["bash", "-c", s_cfg_fail], capture_output=True, text=True, timeout=30)
    assert r_cfg_fail.returncode == 1
    assert "config --format json" in r_cfg_fail.stderr
    assert pending_file.is_file(), "journal must be preserved when compose config fails"

    # (d) Container absent, `docker volume inspect` fails with daemon error -> fail closed & preserve journal!
    s_vol_err = f'''
export UNITARES_STATE_DIR="{state_dir}"
eval "$(sed -n '{_REDIS_HELPER_SED}' "{CLI}")"
_repo_root() {{ echo "{repo}"; }}
_compose() {{
    case "$*" in
        "--profile redis ps -a --services") printf 'postgres-age\\n'; return 0 ;;
        "--profile redis config --format json") printf '%s\\n' '{compose_cfg}'; return 0 ;;
    esac
    return 0
}}
docker() {{
    echo "Cannot connect to the Docker daemon" >&2
    return 1
}}
_prune_pending_legacy_redis_file "{pending_file}"
'''
    r_vol_err = subprocess.run(["bash", "-c", s_vol_err], capture_output=True, text=True, timeout=30)
    assert r_vol_err.returncode == 1
    assert "could not inspect Docker volume" in r_vol_err.stderr
    assert pending_file.is_file(), "journal must be preserved when docker volume inspect fails"


def test_failed_phase2_prune_persists_durable_file_and_next_update_prunes_first(tmp_path):
    """Codex #1: If Phase-2 Redis pruning fails, the durable pending-prune file
    MUST stay on disk (mode 0600). The next update MUST prune those pending
    keys FIRST (failing closed without re-importing if prune still fails) and
    delete the durable file only after pruning succeeds."""
    repo = tmp_path / "repo"
    state_dir = tmp_path / "state"
    (repo / "scripts" / "migration").mkdir(parents=True)
    (repo / "scripts" / "migration" / "migrate_redis_to_postgres.py").write_text("# stub\n")
    (repo / ".env").write_text("POSTGRES_DB=governance\nCOMPOSE_PROJECT_NAME=unitares_dur\n")
    pending_file = state_dir / "pending-redis-prune-unitares_dur.json"

    # Step 1: Phase 1 succeeds, Phase 2 prune FAILS -> durable file stays on disk!
    s1 = f'''
export UNITARES_STATE_DIR="{state_dir}"
eval "$(sed -n '{_REDIS_HELPER_SED}' "{CLI}")"
_repo_root() {{ echo "{repo}"; }}
_compose() {{
    case "$*" in
        "config --format json") printf '%s\\n' '{_DEFAULT_MCP_ENV_CFG}'; return 0 ;;
        "--profile redis ps -a --services") printf 'redis\\n'; return 0 ;;
        "--profile redis ps --status running --services") printf 'redis\\n'; return 0 ;;
        *--delete-keys-file*) echo "redis transiently unreachable" >&2; return 1 ;;
        run*migrate_redis_to_postgres.py*)
            printf '{{"total_scanned":1,"total_migrated":1,"processed_redis_keys":["unitares:oauth:rt:consumed"],"written_pg_keys":{{"oauth_state":["rt:consumed"],"session_bindings":[],"onboard_pins":[],"identity_anchors":[]}}}}\\n'
            return 0 ;;
    esac
    return 0
}}
unset REDIS_URL REDIS_ENABLED REDIS_SENTINEL_HOSTS
_migrate_legacy_redis_state
_finalize_legacy_redis_cutover
'''
    r1 = subprocess.run(["bash", "-c", s1], capture_output=True, text=True, timeout=30)
    assert r1.returncode == 0
    assert "durable pending-prune list retained" in r1.stderr
    assert pending_file.is_file()
    assert stat.S_IMODE(pending_file.stat().st_mode) == 0o600
    assert json.loads(pending_file.read_text())["processed_redis_keys"] == ["unitares:oauth:rt:consumed"]

    # Step 2: Next update while prune STILL fails -> MUST fail closed & NEVER run Phase-1 copy!
    fail_log = tmp_path / "retry_fail.log"
    s2 = f'''
export UNITARES_STATE_DIR="{state_dir}"
eval "$(sed -n '{_REDIS_HELPER_SED}' "{CLI}")"
_repo_root() {{ echo "{repo}"; }}
_compose() {{
    printf '%s\\n' "$*" >> "{fail_log}"
    case "$*" in
        "--profile redis ps -a --services") printf 'redis\\n'; return 0 ;;
        "--profile redis ps --status running --services") printf 'redis\\n'; return 0 ;;
        *--delete-keys-file*) echo "still down" >&2; return 1 ;;
    esac
    return 0
}}
unset REDIS_URL REDIS_ENABLED REDIS_SENTINEL_HOSTS
_migrate_legacy_redis_state
'''
    r2 = subprocess.run(["bash", "-c", s2], capture_output=True, text=True, timeout=30)
    assert r2.returncode == 1
    assert "refusing to re-import stale Redis keys" in r2.stderr
    assert pending_file.is_file()
    assert "--json" not in fail_log.read_text()

    # Step 3: Next update once Redis responds -> prunes pending keys FIRST, removes durable file!
    ok_log = tmp_path / "retry_ok.log"
    ok_pruned = tmp_path / "retry_pruned.json"
    s3 = f'''
export UNITARES_STATE_DIR="{state_dir}"
eval "$(sed -n '{_REDIS_HELPER_SED}' "{CLI}")"
_repo_root() {{ echo "{repo}"; }}
_compose() {{
    printf '%s\\n' "$*" >> "{ok_log}"
    case "$*" in
        "config --format json") printf '%s\\n' '{_DEFAULT_MCP_ENV_CFG}'; return 0 ;;
        "--profile redis ps -a --services") printf 'redis\\n'; return 0 ;;
        "--profile redis ps --status running --services") printf 'redis\\n'; return 0 ;;
        *--delete-keys-file*) cat > "{ok_pruned}"; echo "Legacy Redis prune (applied): 1/1 key(s) removed from Redis"; return 0 ;;
        run*migrate_redis_to_postgres.py*)
            printf '{{"total_scanned":0,"total_migrated":0,"processed_redis_keys":[],"written_pg_keys":{{"oauth_state":[],"session_bindings":[],"onboard_pins":[],"identity_anchors":[]}}}}\\n'
            return 0 ;;
        "--profile redis stop redis") return 0 ;;
    esac
    return 0
}}
unset REDIS_URL REDIS_ENABLED REDIS_SENTINEL_HOSTS
_migrate_legacy_redis_state
_finalize_legacy_redis_cutover
'''
    r3 = subprocess.run(["bash", "-c", s3], capture_output=True, text=True, timeout=30)
    assert r3.returncode == 0, r3.stderr
    assert not pending_file.exists()
    assert json.loads(ok_pruned.read_text())["processed_redis_keys"] == ["unitares:oauth:rt:consumed"]
    lines = ok_log.read_text().splitlines()
    prune_idx = next(i for i, line in enumerate(lines) if "--delete-keys-file -" in line)
    copy_idx = next(i for i, line in enumerate(lines) if "--json" in line)
    assert prune_idx < copy_idx, "pending prune MUST run before any Phase-1 copy"


def test_migrate_legacy_redis_state_fails_closed_and_honors_redis_enabled_precedence(tmp_path):
    """Migration failure must return non-zero without stopping redis; REDIS_URL
    or REDIS_SENTINEL_HOSTS alone opt in (skip), while explicit REDIS_ENABLED=0
    overrides both so migration still runs."""
    repo = tmp_path / "repo"
    state_dir = tmp_path / "state"
    (repo / "scripts" / "migration").mkdir(parents=True)
    (repo / "scripts" / "migration" / "migrate_redis_to_postgres.py").write_text("# stub\n")
    (repo / ".env").write_text("POSTGRES_DB=governance\n")
    log = tmp_path / "compose_fail.log"

    # (a) Confirmed pre-commit rollback (exit 3) leaves rollback enabled and cleans staging.
    fail_script = f'''
export UNITARES_STATE_DIR="{state_dir}"
eval "$(sed -n '{_REDIS_HELPER_SED}' "{CLI}")"
_repo_root() {{ echo "{repo}"; }}
_compose() {{
    printf '%s\\n' "$*" >> "{log}"
    case "$*" in
        "config --format json") printf '%s\\n' '{_DEFAULT_MCP_ENV_CFG}'; return 0 ;;
        "--profile redis ps -a --services") printf 'redis\\n'; return 0 ;;
        "--profile redis ps --status running --services") printf 'redis\\n'; return 0 ;;
        run*migrate_redis_to_postgres.py*) echo "boom pre-commit" >&2; return 3 ;;
    esac
    return 0
}}
unset REDIS_URL REDIS_ENABLED REDIS_SENTINEL_HOSTS
_migrate_legacy_redis_state
rc=$?
echo "RC=$rc BLOCKED=$LEGACY_REDIS_ROLLBACK_BLOCKED"
'''
    fail = subprocess.run(["bash", "-c", fail_script], capture_output=True, text=True, timeout=30)
    assert "RC=1 BLOCKED=0" in fail.stdout
    assert "refusing to orphan existing Redis state" in fail.stderr
    assert "--profile redis stop redis" not in log.read_text()

    # (b) Round-20 Codex #1: ANY non-3 non-zero exit (e.g. 1, 137/SIGKILL)
    # cannot confirm pre-commit rollback -> MUST block automatic rollback,
    # retain non-empty staging output, and refuse _rollback_code!
    for crash_rc in (1, 137):
        amb_state = tmp_path / f"state_amb_{crash_rc}"
        amb_log = tmp_path / f"compose_amb_{crash_rc}.log"
        amb_script = f'''
export UNITARES_STATE_DIR="{amb_state}"
eval "$(sed -n '{_REDIS_HELPER_SED}' "{CLI}")"
_repo_root() {{ echo "{repo}"; }}
_dialectic_frontier_advanced() {{ return 1; }}
_backup_hint() {{ :; }}
git() {{ printf 'GIT_CALLED:%s\\n' "$*" >> "{amb_log}"; return 0; }}
_compose() {{
    printf '%s\\n' "$*" >> "{amb_log}"
    case "$*" in
        "config --format json") printf '%s\\n' '{_DEFAULT_MCP_ENV_CFG}'; return 0 ;;
        "--profile redis ps -a --services") printf 'redis\\n'; return 0 ;;
        "--profile redis ps --status running --services") printf 'redis\\n'; return 0 ;;
        run*migrate_redis_to_postgres.py*) printf 'partial-post-commit-out\\n'; echo "crash {crash_rc}" >&2; return {crash_rc} ;;
    esac
    return 0
}}
_migrate_legacy_redis_state
rc=$?
echo "RC=$rc BLOCKED=$LEGACY_REDIS_ROLLBACK_BLOCKED"
_rollback_code "{repo}" "v5.2.0" "deadbeef" "v5.3.0" || true
'''
        amb = subprocess.run(["bash", "-c", amb_script], capture_output=True, text=True, timeout=30)
        assert "RC=1 BLOCKED=1" in amb.stdout, amb.stderr
        assert f"exited {crash_rc} without confirming pre-commit rollback" in amb.stderr
        assert "REFUSING automatic code rollback" in amb.stderr
        amb_text = amb_log.read_text()
        assert "GIT_CALLED:" not in amb_text
        assert "stop governance-mcp lease-plane" in amb_text
        retained = list(amb_state.glob(".redis-mig-out.*"))
        assert len(retained) == 1 and "partial-post-commit-out" in retained[0].read_text()

    # Resolved governance-mcp environment (dict OR list form):
    # - UNITARES_SESSION_MIRROR_APPLY=0 stays Redis-primary and skips migration.
    # - REDIS_URL / REDIS_SENTINEL_HOSTS with APPLY default ON skips once
    #   pg-primary-reconciled-<project>.stamp is already present (first-time
    #   rolling reconciliation is tested separately below).
    optin_cfgs = [
        (True, {"services": {"governance-mcp": {"environment": {"REDIS_URL": "redis://redis:6379/0", "REDIS_ENABLED": ""}}}}),
        (True, {"services": {"governance-mcp": {"environment": ["REDIS_SENTINEL_HOSTS=s1:26379,s2:26379", "REDIS_ENABLED="]}}}),
        (False, {"services": {"governance-mcp": {"environment": {"UNITARES_SESSION_MIRROR_APPLY": "0"}}}}),
    ]
    for idx, (needs_stamp, cfg) in enumerate(optin_cfgs):
        cfg_json = json.dumps(cfg, separators=(",", ":"))
        opt_state = tmp_path / f"state_optin_{idx}"
        opt_state.mkdir()
        if needs_stamp:
            (opt_state / "pg-primary-reconciled-repo.stamp").write_text("reconciled\n")
        opt_log = tmp_path / f"compose_optin_{idx}.log"
        opt_script = f'''
export UNITARES_STATE_DIR="{opt_state}"
eval "$(sed -n '{_REDIS_HELPER_SED}' "{CLI}")"
_repo_root() {{ echo "{repo}"; }}
_compose() {{
    printf '%s\\n' "$*" >> "{opt_log}"
    case "$*" in
        "config --format json") printf '%s\\n' '{cfg_json}'; return 0 ;;
    esac
    return 0
}}
_migrate_legacy_redis_state
'''
        opt = subprocess.run(["bash", "-c", opt_script], capture_output=True, text=True, timeout=30)
        assert opt.returncode == 0, opt.stderr
        assert all(line == "config --format json" for line in opt_log.read_text().splitlines())

    # REDIS_URL set PLUS explicit REDIS_ENABLED=0 -> disabled (matches redis_client.py),
    # so migration MUST still run!
    dis_cfg = json.dumps(
        {
            "services": {
                "governance-mcp": {
                    "environment": {
                        "REDIS_URL": "redis://redis:6379/0",
                        "REDIS_ENABLED": "0",
                        "UNITARES_SESSION_MIRROR_APPLY": "0",
                    }
                }
            }
        },
        separators=(",", ":"),
    )
    dis_log = tmp_path / "compose_disabled_override.log"
    dis_script = f'''
export UNITARES_STATE_DIR="{state_dir}"
eval "$(sed -n '{_REDIS_HELPER_SED}' "{CLI}")"
_repo_root() {{ echo "{repo}"; }}
_compose() {{
    printf '%s\\n' "$*" >> "{dis_log}"
    case "$*" in
        "config --format json") printf '%s\\n' '{dis_cfg}'; return 0 ;;
        "--profile redis ps -a --services") printf 'redis\\n'; return 0 ;;
        "--profile redis ps --status running --services") printf 'redis\\n'; return 0 ;;
        run*migrate_redis_to_postgres.py*)
            printf '{{"total_scanned":1,"total_migrated":1,"processed_redis_keys":["session:s1"],"written_pg_keys":{{"oauth_state":[],"session_bindings":["s1"],"onboard_pins":[],"identity_anchors":[]}}}}\\n'
            return 0 ;;
    esac
    return 0
}}
_migrate_legacy_redis_state
_cleanup_legacy_redis_cutover_state
'''
    dis = subprocess.run(["bash", "-c", dis_script], capture_output=True, text=True, timeout=30)
    assert dis.returncode == 0, dis.stderr
    assert "1/1 key(s) migrated" in dis.stdout
    assert "migrate_redis_to_postgres.py" in dis_log.read_text()

    # Round-14 Codex #1: `_compose config --format json` failure MUST fail closed
    # (never silently skipping migration!).
    err_state_dir = tmp_path / "state_cfg_err"
    err_script = f'''
export UNITARES_STATE_DIR="{err_state_dir}"
eval "$(sed -n '{_REDIS_HELPER_SED}' "{CLI}")"
_repo_root() {{ echo "{repo}"; }}
_compose() {{
    case "$*" in
        "config --format json") echo "compose parse error" >&2; return 1 ;;
    esac
    return 0
}}
_migrate_legacy_redis_state
'''
    err_out = subprocess.run(["bash", "-c", err_script], capture_output=True, text=True, timeout=30)
    assert err_out.returncode == 1
    assert "could not determine effective governance-mcp Redis configuration" in err_out.stderr

    # Round-14 Codex #1 live check (when docker compose is available): inline
    # `# comment` in `.env` (`REDIS_ENABLED=0 # disable optional Redis`) is
    # resolved by real `docker compose config --format json` to `0`, so
    # `_redis_is_opted_in` returns 1 (NOT opted in).
    import shutil

    try:
        has_compose = (
            shutil.which("docker") is not None
            and subprocess.run(
                ["docker", "compose", "version"], capture_output=True
            ).returncode
            == 0
        )
    except OSError:
        has_compose = False
    if has_compose:
        live_dir = tmp_path / "live_inline_comment"
        live_dir.mkdir()
        (live_dir / "docker-compose.yml").write_text(
            "services:\n"
            "  governance-mcp:\n"
            "    image: alpine:latest\n"
            "    environment:\n"
            "      REDIS_URL: ${REDIS_URL:-}\n"
            "      REDIS_ENABLED: ${REDIS_ENABLED:-}\n"
            "      REDIS_SENTINEL_HOSTS: ${REDIS_SENTINEL_HOSTS:-}\n"
            "      UNITARES_SESSION_MIRROR_APPLY: ${UNITARES_SESSION_MIRROR_APPLY:-}\n",
            encoding="utf-8",
        )
        (live_dir / ".env").write_text(
            "REDIS_URL=redis://redis:6379/0\n"
            "REDIS_ENABLED=0 # disable optional Redis\n",
            encoding="utf-8",
        )
        live_script = f'''
unset REDIS_URL REDIS_ENABLED REDIS_SENTINEL_HOSTS UNITARES_SESSION_MIRROR_APPLY
eval "$(sed -n '/^_compose()/,/^}}/p;{ _REDIS_HELPER_SED }' "{CLI}")"
_repo_root() {{ echo "{live_dir}"; }}
_redis_is_opted_in
echo "OPT_RC=$?"
'''
        live_out = subprocess.run(["bash", "-c", live_script], capture_output=True, text=True, timeout=30)
        assert "OPT_RC=1" in live_out.stdout, live_out.stderr


def test_absent_redis_container_guards_unmigrated_storage_and_honors_retired_stamp(tmp_path):
    """Round-12 Codex #2: when the redis container is absent (e.g. operator ran
    'docker compose down' before 'unitares update'):
    (a) un-stamped lingering redis-data volume fails closed with migration &
        removal instructions;
    (b) confirmed-absent redis-data volume succeeds cleanly (fresh install);
    (c) clean migration+prune writes redis-retired-<project>.stamp bound to
        vol|<name>|<CreatedAt> -> subsequent update after 'docker compose down'
        on the SAME volume succeeds cleanly, while a recreated volume with a
        different CreatedAt fails closed again;
    (d) a pending-prune journal STILL fails closed even when an older
        redis-retired stamp matches the volume."""
    repo = tmp_path / "repo"
    state_dir = tmp_path / "state"
    (repo / "scripts" / "migration").mkdir(parents=True)
    (repo / "scripts" / "migration" / "migrate_redis_to_postgres.py").write_text("# stub\n")
    (repo / ".env").write_text("POSTGRES_DB=governance\nCOMPOSE_PROJECT_NAME=unitares_r12\n")

    compose_cfg = json.dumps(
        {
            "name": "unitares_r12",
            "services": {
                "redis": {
                    "volumes": [{"type": "volume", "source": "redis-data", "target": "/data"}]
                }
            },
            "volumes": {"redis-data": {"name": "unitares_r12_redis-data"}},
        },
        separators=(",", ":"),
    )
    stamp_file = state_dir / "redis-retired-unitares_r12.stamp"
    pending_file = state_dir / "pending-redis-prune-unitares_r12.json"

    # (a) Absent redis container + unstamped lingering volume -> fails closed!
    s_unstamped = f'''
export UNITARES_STATE_DIR="{state_dir}"
unset REDIS_URL REDIS_ENABLED REDIS_SENTINEL_HOSTS
eval "$(sed -n '{_REDIS_HELPER_SED}' "{CLI}")"
_repo_root() {{ echo "{repo}"; }}
_compose() {{
    case "$*" in
        "config --format json") printf '%s\\n' '{_DEFAULT_MCP_ENV_CFG}'; return 0 ;;
        "--profile redis ps -a --services") printf 'postgres-age\\ngovernance-mcp\\n'; return 0 ;;
        "--profile redis config --format json") printf '%s\\n' '{compose_cfg}'; return 0 ;;
    esac
    return 0
}}
docker() {{
    if [ "$1" = "volume" ] && [ "$2" = "inspect" ] && [ "$3" = "unitares_r12_redis-data" ]; then
        printf '[{{"Name":"unitares_r12_redis-data","CreatedAt":"2026-12-27T01:00:00Z"}}]\\n'
        return 0
    fi
    return 1
}}
_migrate_legacy_redis_state
'''
    r_a = subprocess.run(["bash", "-c", s_unstamped], capture_output=True, text=True, timeout=30)
    assert r_a.returncode == 1
    assert "unmigrated Redis storage still exists" in r_a.stderr
    assert "unitares_r12_redis-data" in r_a.stderr
    assert "docker compose --profile redis up -d redis" in r_a.stderr
    assert "docker volume rm" in r_a.stderr

    # (b) Absent redis container + confirmed absent volume -> succeeds cleanly!
    s_fresh = f'''
export UNITARES_STATE_DIR="{state_dir}"
unset REDIS_URL REDIS_ENABLED REDIS_SENTINEL_HOSTS
eval "$(sed -n '{_REDIS_HELPER_SED}' "{CLI}")"
_repo_root() {{ echo "{repo}"; }}
_compose() {{
    case "$*" in
        "config --format json") printf '%s\\n' '{_DEFAULT_MCP_ENV_CFG}'; return 0 ;;
        "--profile redis ps -a --services") printf 'postgres-age\\ngovernance-mcp\\n'; return 0 ;;
        "--profile redis config --format json") printf '%s\\n' '{compose_cfg}'; return 0 ;;
    esac
    return 0
}}
docker() {{
    if [ "$1" = "volume" ] && [ "$2" = "inspect" ]; then
        echo "Error: No such volume: $3" >&2
        return 1
    fi
    return 1
}}
_migrate_legacy_redis_state
'''
    r_b = subprocess.run(["bash", "-c", s_fresh], capture_output=True, text=True, timeout=30)
    assert r_b.returncode == 0, r_b.stderr

    # (c) Clean Phase 1 + Phase 2 prune writes stamp bound to CreatedAt;
    #     subsequent update after 'compose down' with SAME CreatedAt succeeds,
    #     while a recreated volume (different CreatedAt) fails closed again!
    s_cutover = f'''
export UNITARES_STATE_DIR="{state_dir}"
unset REDIS_URL REDIS_ENABLED REDIS_SENTINEL_HOSTS
eval "$(sed -n '{_REDIS_HELPER_SED}' "{CLI}")"
_repo_root() {{ echo "{repo}"; }}
_compose() {{
    case "$*" in
        "config --format json") printf '%s\\n' '{_DEFAULT_MCP_ENV_CFG}'; return 0 ;;
        "--profile redis ps -a --services") printf 'postgres-age\\nredis\\n'; return 0 ;;
        "--profile redis ps --status running --services") printf 'redis\\n'; return 0 ;;
        "--profile redis config --format json") printf '%s\\n' '{compose_cfg}'; return 0 ;;
        *--delete-keys-file*) echo "Legacy Redis prune (applied): 1/1 key(s) removed"; return 0 ;;
        run*migrate_redis_to_postgres.py*)
            printf '{{"total_scanned":1,"total_migrated":1,"processed_redis_keys":["session:s1"],"written_pg_keys":{{"oauth_state":[],"session_bindings":["s1"],"onboard_pins":[],"identity_anchors":[],"provider_cooldowns":[]}}}}\\n'
            return 0 ;;
        "--profile redis stop redis") return 0 ;;
    esac
    return 0
}}
docker() {{
    if [ "$1" = "volume" ] && [ "$2" = "inspect" ] && [ "$3" = "unitares_r12_redis-data" ]; then
        printf '[{{"Name":"unitares_r12_redis-data","CreatedAt":"2026-12-27T01:00:00Z"}}]\\n'
        return 0
    fi
    return 1
}}
_migrate_legacy_redis_state
_finalize_legacy_redis_cutover
'''
    r_c1 = subprocess.run(["bash", "-c", s_cutover], capture_output=True, text=True, timeout=30)
    assert r_c1.returncode == 0, r_c1.stderr
    assert stamp_file.is_file()
    assert stamp_file.read_text(encoding="utf-8").strip() == "vol|unitares_r12_redis-data|2026-12-27T01:00:00Z"
    assert not pending_file.exists()

    # Same volume after `docker compose down` -> matches stamp -> succeeds!
    r_c2 = subprocess.run(["bash", "-c", s_unstamped], capture_output=True, text=True, timeout=30)
    assert r_c2.returncode == 0, r_c2.stderr

    # Recreated volume with NEW CreatedAt -> stamp mismatch -> fails closed!
    s_recreated = s_unstamped.replace("2026-12-27T01:00:00Z", "2026-12-28T09:30:00Z")
    r_c3 = subprocess.run(["bash", "-c", s_recreated], capture_output=True, text=True, timeout=30)
    assert r_c3.returncode == 1
    assert "unmigrated Redis storage still exists" in r_c3.stderr

    # (d) Pending-prune journal MUST ignore the matching retired stamp and fail closed!
    pending_file.write_text(
        json.dumps({"processed_redis_keys": ["unitares:oauth:rt:still-pending"]}),
        encoding="utf-8",
    )
    r_d = subprocess.run(["bash", "-c", s_unstamped], capture_output=True, text=True, timeout=30)
    assert r_d.returncode == 1
    assert "unpruned Redis storage still exists" in r_d.stderr
    assert pending_file.is_file(), "pending-prune journal must be preserved even when retired stamp exists"


def test_pending_prune_journal_fsyncs_file_and_parent_dir_and_fails_closed(tmp_path):
    """Round-22 Codex #1: publishing pending-redis-prune-<project>.json must
    os.fsync BOTH the journal file descriptor (before os.replace) and its
    parent directory descriptor (after os.replace), and fail closed (blocking
    rollback and preventing writer startup) if fsync fails."""
    repo = tmp_path / "repo"
    state_dir = tmp_path / "state_fsync"
    (repo / "scripts" / "migration").mkdir(parents=True)
    (repo / "scripts" / "migration" / "migrate_redis_to_postgres.py").write_text("# stub\n")
    (repo / ".env").write_text("POSTGRES_DB=governance\nCOMPOSE_PROJECT_NAME=unitares_fsync\n")

    site_dir = tmp_path / "site_spy"
    site_dir.mkdir()
    fsync_log = tmp_path / "fsync.log"
    (site_dir / "sitecustomize.py").write_text(
        "import os, stat\n"
        "_orig_fsync = os.fsync\n"
        "def _spy_fsync(fd):\n"
        "    st = os.fstat(fd)\n"
        "    kind = 'DIR' if stat.S_ISDIR(st.st_mode) else ('REG' if stat.S_ISREG(st.st_mode) else 'OTHER')\n"
        "    log_path = os.environ.get('FSYNC_SPY_LOG')\n"
        "    if log_path:\n"
        "        with open(log_path, 'a', encoding='utf-8') as f:\n"
        "            f.write(kind + '\\n')\n"
        "    fail_on = os.environ.get('FSYNC_FAIL_ON', '')\n"
        "    if fail_on and fail_on == kind:\n"
        "        raise OSError(5, 'simulated EIO on ' + kind)\n"
        "    return _orig_fsync(fd)\n"
        "os.fsync = _spy_fsync\n",
        encoding="utf-8",
    )

    def _run(fail_on: str, run_state: Path):
        script = f'''
export PYTHONPATH="{site_dir}${{PYTHONPATH:+:$PYTHONPATH}}"
export FSYNC_SPY_LOG="{fsync_log}"
export FSYNC_FAIL_ON="{fail_on}"
export UNITARES_STATE_DIR="{run_state}"
eval "$(sed -n '{_REDIS_HELPER_SED}' "{CLI}")"
_repo_root() {{ echo "{repo}"; }}
_compose() {{
    case "$*" in
        "config --format json") printf '%s\\n' '{_DEFAULT_MCP_ENV_CFG}'; return 0 ;;
        "--profile redis ps -a --services") printf 'redis\\n'; return 0 ;;
        "--profile redis ps --status running --services") printf 'redis\\n'; return 0 ;;
        run*migrate_redis_to_postgres.py*)
            printf '{{"total_scanned":1,"total_migrated":1,"processed_redis_keys":["unitares:oauth:rt:1"],"written_pg_keys":{{"oauth_state":["rt:1"],"session_bindings":[],"onboard_pins":[],"identity_anchors":[],"provider_cooldowns":[]}}}}\\n'
            return 0 ;;
    esac
    return 0
}}
_migrate_legacy_redis_state
rc=$?
echo "RC=$rc BLOCKED=$LEGACY_REDIS_ROLLBACK_BLOCKED"
'''
        return subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=30)

    # 1. Happy path: fsyncs regular file fd FIRST, then parent directory fd!
    ok = _run("", state_dir)
    assert "RC=0 BLOCKED=0" in ok.stdout, ok.stderr
    assert (state_dir / "pending-redis-prune-unitares_fsync.json").is_file()
    assert fsync_log.read_text(encoding="utf-8").splitlines() == ["REG", "DIR"]

    # 2. Failure on either file fsync OR directory fsync fails closed & blocks rollback!
    for fail_kind in ("REG", "DIR"):
        fsync_log.unlink(missing_ok=True)
        bad_state = tmp_path / f"state_fsync_fail_{fail_kind}"
        bad = _run(fail_kind, bad_state)
        assert "RC=1 BLOCKED=1" in bad.stdout, bad.stderr
        assert "blocking automatic rollback" in bad.stderr


def test_build_failure_reverts_pg_and_rolls_back_while_post_build_up_failure_fences(tmp_path):
    """Claude #2: separating 'compose build' before _mark_legacy_redis_cutover_started
    lets pre-start image-build failures revert Phase-1 PG copies and roll back
    cleanly (leaving Redis intact), while post-build 'compose up -d --no-build --wait'
    failures trip the point-of-no-return fence and require forward recovery."""
    repo = tmp_path / "repo"
    (repo / "scripts" / "migration").mkdir(parents=True)
    (repo / "scripts" / "migration" / "migrate_redis_to_postgres.py").write_text("# stub\n")
    (repo / ".env").write_text("POSTGRES_DB=governance\nCOMPOSE_PROJECT_NAME=unitares_build_split\n")

    def _run_scenario(fail_step: str, state_dir: Path, log: Path):
        script = f'''
export UNITARES_STATE_DIR="{state_dir}"
unset REDIS_URL REDIS_ENABLED REDIS_SENTINEL_HOSTS
eval "$(sed -n '{_REDIS_HELPER_SED}' "{CLI}")"
_repo_root() {{ echo "{repo}"; }}
_dialectic_frontier_advanced() {{ return 1; }}
_backup_hint() {{ :; }}
git() {{ printf 'GIT_CALLED:%s\\n' "$*" >> "{log}"; return 0; }}
_compose() {{
    printf '%s\\n' "$*" >> "{log}"
    case "$*" in
        "config --format json") printf '%s\\n' '{_DEFAULT_MCP_ENV_CFG}'; return 0 ;;
        "--profile redis ps -a --services") printf 'redis\\n'; return 0 ;;
        "--profile redis ps --status running --services") printf 'redis\\n'; return 0 ;;
        *--revert-pg-keys-file*) echo "Legacy Redis PG revert (applied): 1/1 row(s) deleted"; return 0 ;;
        run*migrate_redis_to_postgres.py*)
            printf '{{"total_scanned":1,"total_migrated":1,"processed_redis_keys":["unitares:oauth:rt:1"],"written_pg_keys":{{"oauth_state":["rt:1"],"session_bindings":[],"onboard_pins":[],"identity_anchors":[],"provider_cooldowns":[]}}}}\\n'
            return 0 ;;
        "build")
            [ "{fail_step}" = "build" ] && return 1 || return 0 ;;
        "up -d --no-build --wait")
            [ "{fail_step}" = "up" ] && return 1 || return 0 ;;
    esac
    return 0
}}
_migrate_legacy_redis_state
if ! _build_and_start_updated_stack; then
    echo "FAILED_BLOCKED=$LEGACY_REDIS_ROLLBACK_BLOCKED"
    if [ "${{LEGACY_REDIS_ROLLBACK_BLOCKED:-0}}" = "1" ]; then
        _refuse_legacy_redis_rollback "v5.3.0" || true
    else
        _revert_legacy_redis_migration
        _rollback_code "{repo}" "v5.2.0" "deadbeef" "v5.3.0" || true
    fi
fi
'''
        return subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=30)

    # Case A: compose build fails BEFORE new containers launch -> reverts PG, removes journal, rolls back!
    state_build = tmp_path / "state_build_fail"
    log_build = tmp_path / "build_fail.log"
    out_build = _run_scenario("build", state_build, log_build)
    assert out_build.returncode == 0, out_build.stderr
    assert "FAILED_BLOCKED=0" in out_build.stdout
    assert "Rolling the code back to v5.2.0" in out_build.stderr
    assert not (state_build / "pending-redis-prune-unitares_build_split.json").exists()
    build_calls = log_build.read_text(encoding="utf-8")
    assert "\nbuild\n" in f"\n{build_calls}"
    assert "up -d --no-build --wait" not in build_calls
    assert "--revert-pg-keys-file -" in build_calls
    assert "GIT_CALLED:-C" in build_calls

    # Case B: compose build succeeds, then compose up -d --no-build --wait fails -> fenced!
    state_up = tmp_path / "state_up_fail"
    log_up = tmp_path / "up_fail.log"
    out_up = _run_scenario("up", state_up, log_up)
    assert out_up.returncode == 0, out_up.stderr
    assert "FAILED_BLOCKED=1" in out_up.stdout
    assert "REFUSING automatic code rollback" in out_up.stderr
    assert (state_up / "pending-redis-prune-unitares_build_split.json").is_file()
    up_calls = log_up.read_text(encoding="utf-8")
    assert "\nbuild\n" in f"\n{up_calls}"
    assert "\nup -d --no-build --wait\n" in f"\n{up_calls}"
    assert "--revert-pg-keys-file" not in up_calls
    assert "GIT_CALLED:" not in up_calls
    assert "stop governance-mcp lease-plane" in up_calls


def test_stopped_retired_redis_container_honors_stamp_and_skips_restart(tmp_path):
    """Claude #5: after a clean cutover stops redis (leaving the stopped
    container in 'compose ps -a') and writes redis-retired-<project>.stamp,
    a subsequent update with that stopped container present MUST skip starting
    redis and skip running migrate_redis_to_postgres.py; if redis IS running or
    the volume fingerprint changes, migration still runs."""
    repo = tmp_path / "repo"
    state_dir = tmp_path / "state_stopped_stamp"
    (repo / "scripts" / "migration").mkdir(parents=True)
    (repo / "scripts" / "migration" / "migrate_redis_to_postgres.py").write_text("# stub\n")
    (repo / ".env").write_text("POSTGRES_DB=governance\nCOMPOSE_PROJECT_NAME=unitares_stopped\n")

    compose_cfg = json.dumps(
        {
            "name": "unitares_stopped",
            "services": {
                "redis": {
                    "volumes": [{"type": "volume", "source": "redis-data", "target": "/data"}]
                }
            },
            "volumes": {"redis-data": {"name": "unitares_stopped_redis-data"}},
        },
        separators=(",", ":"),
    )

    def _run_update(*, running_redis: bool, vol_created: str, finalize: bool, log: Path):
        running_out = "postgres-age\\nredis\\n" if running_redis else "postgres-age\\n"
        fin_line = "_finalize_legacy_redis_cutover" if finalize else ""
        script = f'''
export UNITARES_STATE_DIR="{state_dir}"
unset REDIS_URL REDIS_ENABLED REDIS_SENTINEL_HOSTS
eval "$(sed -n '{_REDIS_HELPER_SED}' "{CLI}")"
_repo_root() {{ echo "{repo}"; }}
_compose() {{
    printf '%s\\n' "$*" >> "{log}"
    case "$*" in
        "config --format json") printf '%s\\n' '{_DEFAULT_MCP_ENV_CFG}'; return 0 ;;
        "--profile redis ps -a --services") printf 'postgres-age\\nredis\\n'; return 0 ;;
        "--profile redis ps --status running --services") printf '{running_out}'; return 0 ;;
        "--profile redis config --format json") printf '%s\\n' '{compose_cfg}'; return 0 ;;
        "--profile redis start redis") return 0 ;;
        "--profile redis stop redis") return 0 ;;
        *--delete-keys-file*) echo "Legacy Redis prune (applied): 1/1 key(s) removed"; return 0 ;;
        run*migrate_redis_to_postgres.py*)
            printf '{{"total_scanned":1,"total_migrated":1,"processed_redis_keys":["session:s1"],"written_pg_keys":{{"oauth_state":[],"session_bindings":["s1"],"onboard_pins":[],"identity_anchors":[],"provider_cooldowns":[]}}}}\\n'
            return 0 ;;
    esac
    return 0
}}
docker() {{
    if [ "$1" = "volume" ] && [ "$2" = "inspect" ] && [ "$3" = "unitares_stopped_redis-data" ]; then
        printf '[{{"Name":"unitares_stopped_redis-data","CreatedAt":"{vol_created}"}}]\\n'
        return 0
    fi
    return 1
}}
_migrate_legacy_redis_state
{fin_line}
'''
        return subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=30)

    # 1. First cutover migrates, prunes, stops redis, and writes redis-retired stamp.
    log1 = tmp_path / "run1.log"
    r1 = _run_update(running_redis=True, vol_created="2026-12-27T01:00:00Z", finalize=True, log=log1)
    assert r1.returncode == 0, r1.stderr
    assert (state_dir / "redis-retired-unitares_stopped.stamp").is_file()

    # 2. Next update with STOPPED redis container & matching volume -> skips start & migration!
    log2 = tmp_path / "run2.log"
    r2 = _run_update(running_redis=False, vol_created="2026-12-27T01:00:00Z", finalize=False, log=log2)
    assert r2.returncode == 0, r2.stderr
    calls2 = log2.read_text(encoding="utf-8")
    assert "--profile redis start redis" not in calls2
    assert "migrate_redis_to_postgres.py" not in calls2

    # 3. If the stopped container's volume was recreated (new CreatedAt) -> runs migration!
    log3 = tmp_path / "run3.log"
    r3 = _run_update(running_redis=False, vol_created="2026-12-28T11:00:00Z", finalize=True, log=log3)
    assert r3.returncode == 0, r3.stderr
    calls3 = log3.read_text(encoding="utf-8")
    assert "--profile redis start redis" in calls3
    assert "migrate_redis_to_postgres.py" in calls3

    # 4. If redis IS running even with a matching stamp -> still runs migration!
    log4 = tmp_path / "run4.log"
    r4 = _run_update(running_redis=True, vol_created="2026-12-28T11:00:00Z", finalize=True, log=log4)
    assert r4.returncode == 0, r4.stderr
    calls4 = log4.read_text(encoding="utf-8")
    assert "migrate_redis_to_postgres.py" in calls4


def test_phase1_image_build_failure_allows_clean_rollback_without_blocking(tmp_path):
    """Claude [P2] #1: _migrate_legacy_redis_state builds governance-mcp BEFORE
    running the Phase-1 migration container with --no-build. If building the
    image fails before PG is touched, LEGACY_REDIS_ROLLBACK_BLOCKED stays 0,
    migrate_redis_to_postgres.py never runs, staging files are cleaned up, and
    code rollback leaves Redis intact."""
    repo = tmp_path / "repo"
    state_dir = tmp_path / "state_p1_build_fail"
    (repo / "scripts" / "migration").mkdir(parents=True)
    (repo / "scripts" / "migration" / "migrate_redis_to_postgres.py").write_text("# stub\n")
    (repo / ".env").write_text("POSTGRES_DB=governance\nCOMPOSE_PROJECT_NAME=unitares_p1build\n")
    log_fail = tmp_path / "p1_build_fail.log"
    log_ok = tmp_path / "p1_build_ok.log"

    s_fail = f'''
export UNITARES_STATE_DIR="{state_dir}"
unset REDIS_URL REDIS_ENABLED REDIS_SENTINEL_HOSTS
eval "$(sed -n '{_REDIS_HELPER_SED}' "{CLI}")"
_repo_root() {{ echo "{repo}"; }}
_dialectic_frontier_advanced() {{ return 1; }}
_backup_hint() {{ :; }}
git() {{ printf 'GIT_CALLED:%s\\n' "$*" >> "{log_fail}"; return 0; }}
_compose() {{
    printf '%s\\n' "$*" >> "{log_fail}"
    case "$*" in
        "config --format json") printf '%s\\n' '{_DEFAULT_MCP_ENV_CFG}'; return 0 ;;
        "--profile redis ps -a --services") printf 'redis\\n'; return 0 ;;
        "--profile redis ps --status running --services") printf 'redis\\n'; return 0 ;;
        "build governance-mcp") return 1 ;;
    esac
    return 0
}}
if ! _migrate_legacy_redis_state; then
    echo "P1_FAIL_BLOCKED=$LEGACY_REDIS_ROLLBACK_BLOCKED"
    if [ "${{LEGACY_REDIS_ROLLBACK_BLOCKED:-0}}" = "0" ]; then
        _rollback_code "{repo}" "v5.2.0" "deadbeef" "v5.3.0" || true
    fi
fi
'''
    r_fail = subprocess.run(["bash", "-c", s_fail], capture_output=True, text=True, timeout=30)
    assert r_fail.returncode == 0, r_fail.stderr
    assert "P1_FAIL_BLOCKED=0" in r_fail.stdout
    assert "could not build governance-mcp image before legacy Redis migration" in r_fail.stderr
    assert "Rolling the code back to v5.2.0" in r_fail.stderr
    calls_fail = log_fail.read_text(encoding="utf-8")
    assert "build governance-mcp" in calls_fail
    assert "migrate_redis_to_postgres.py" not in calls_fail
    assert "GIT_CALLED:-C" in calls_fail
    assert not list(state_dir.glob("*"))

    # Happy path confirms build governance-mcp runs BEFORE Phase-1 _compose run
    # and does NOT pass invalid --no-build to 'docker compose run' (only 'up' accepts --no-build).
    state_ok = tmp_path / "state_p1_build_ok"
    s_ok = f'''
export UNITARES_STATE_DIR="{state_ok}"
unset REDIS_URL REDIS_ENABLED REDIS_SENTINEL_HOSTS
eval "$(sed -n '{_REDIS_HELPER_SED}' "{CLI}")"
_repo_root() {{ echo "{repo}"; }}
_compose() {{
    printf '%s\\n' "$*" >> "{log_ok}"
    case "$*" in
        "config --format json") printf '%s\\n' '{_DEFAULT_MCP_ENV_CFG}'; return 0 ;;
        "--profile redis ps -a --services") printf 'redis\\n'; return 0 ;;
        "--profile redis ps --status running --services") printf 'redis\\n'; return 0 ;;
        "build governance-mcp") return 0 ;;
        run*migrate_redis_to_postgres.py*)
            printf '{{"total_scanned":1,"total_migrated":1,"processed_redis_keys":["session:s1"],"written_pg_keys":{{"oauth_state":[],"session_bindings":["s1"],"onboard_pins":[],"identity_anchors":[],"provider_cooldowns":[]}}}}\\n'
            return 0 ;;
    esac
    return 0
}}
_migrate_legacy_redis_state
'''
    r_ok = subprocess.run(["bash", "-c", s_ok], capture_output=True, text=True, timeout=30)
    assert r_ok.returncode == 0, r_ok.stderr
    calls_ok = log_ok.read_text(encoding="utf-8").splitlines()
    build_idx = next(i for i, line in enumerate(calls_ok) if line == "build governance-mcp")
    run_idx = next(i for i, line in enumerate(calls_ok) if "migrate_redis_to_postgres.py" in line)
    assert build_idx < run_idx
    assert "--no-build" not in calls_ok[run_idx]


def test_same_target_failed_legacy_redis_migration_refuses_to_restart_detached_writers(tmp_path):
    """Round-26 Claude [P2] #1: when the checkout is already on target and
    _migrate_legacy_redis_state() fails (e.g. exit 3 owner conflict),
    _recover_same_target_migration_failure() must NOT run '_compose up' on the
    new optional-Redis Compose config — it must keep writers stopped and print
    recovery instructions (while cross-version _rollback_code still rolls back
    cleanly on exit 3)."""
    repo = tmp_path / "repo"
    state_dir = tmp_path / "state_same_target"
    (repo / "scripts" / "migration").mkdir(parents=True)
    (repo / "scripts" / "migration" / "migrate_redis_to_postgres.py").write_text("# stub\n")
    (repo / ".env").write_text("POSTGRES_DB=governance\nCOMPOSE_PROJECT_NAME=unitares_st_fail\n")
    log = tmp_path / "same_target_fail.log"

    script = f'''
export UNITARES_STATE_DIR="{state_dir}"
unset REDIS_URL REDIS_ENABLED REDIS_SENTINEL_HOSTS
eval "$(sed -n '{_REDIS_HELPER_SED}' "{CLI}")"
_repo_root() {{ echo "{repo}"; }}
_dialectic_frontier_advanced() {{ return 1; }}
_backup_hint() {{ :; }}
MIGRATION_RUNNING_BEFORE="governance-mcp lease-plane"
MIGRATION_RUNNING_BEFORE_OK=1
_compose() {{
    printf '%s\\n' "$*" >> "{log}"
    case "$*" in
        "config --format json") printf '%s\\n' '{_DEFAULT_MCP_ENV_CFG}'; return 0 ;;
        "--profile redis ps -a --services") printf 'redis\\n'; return 0 ;;
        "--profile redis ps --status running --services") printf 'redis\\n'; return 0 ;;
        "build governance-mcp") return 0 ;;
        run*migrate_redis_to_postgres.py*)
            echo "warning: owner conflict in session_bindings" >&2
            return 3 ;;
    esac
    return 0
}}
if ! _migrate_legacy_redis_state; then
    echo "MIG_FAILED=$LEGACY_REDIS_MIGRATION_FAILED ROLLBACK_BLOCKED=$LEGACY_REDIS_ROLLBACK_BLOCKED"
    _recover_same_target_migration_failure "v5.3.0" || true
fi
'''
    out = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    assert "MIG_FAILED=1 ROLLBACK_BLOCKED=0" in out.stdout
    assert "REFUSING to restart application services on v5.3.0 with optional Redis detached" in out.stderr
    assert "UNITARES_PREFER_REDIS_MIGRATION=1 unitares update" in out.stderr
    assert "docker compose --profile redis up -d" in out.stderr
    calls = log.read_text(encoding="utf-8")
    assert "stop governance-mcp lease-plane" in calls
    assert "up -d" not in calls


def test_prefer_redis_migration_env_completes_two_phase_cutover_and_subsequent_update_skips(tmp_path):
    """Round-31 Codex [P1] #1: UNITARES_PREFER_REDIS_MIGRATION=1 passes
    --prefer-redis in Phase 1, fences automatic rollback forward-only when
    pre-existing PG shadow rows are overwritten/pruned, completes Phase-2 Redis
    key pruning + stops redis + writes redis-retired-<project>.stamp, and
    causes a subsequent unitares update to skip migration cleanly without
    touching migrated PG rows."""
    repo = tmp_path / "repo"
    state_dir = tmp_path / "state_prefer_redis"
    (repo / "scripts" / "migration").mkdir(parents=True)
    (repo / "scripts" / "migration" / "migrate_redis_to_postgres.py").write_text("# stub\n")
    (repo / ".env").write_text("POSTGRES_DB=governance\nCOMPOSE_PROJECT_NAME=unitares_pref_e2e\n")
    log = tmp_path / "prefer_redis.log"
    compose_cfg = json.dumps(
        {
            "name": "unitares_pref_e2e",
            "services": {
                "redis": {
                    "volumes": [{"type": "volume", "source": "redis-data", "target": "/data"}]
                }
            },
            "volumes": {"redis-data": {"name": "unitares_pref_e2e_redis-data"}},
        },
        separators=(",", ":"),
    )

    script = f'''
export UNITARES_STATE_DIR="{state_dir}"
export UNITARES_PREFER_REDIS_MIGRATION=1
unset REDIS_URL REDIS_ENABLED REDIS_SENTINEL_HOSTS
eval "$(sed -n '{_REDIS_HELPER_SED}' "{CLI}")"
_repo_root() {{ echo "{repo}"; }}
REDIS_RUNNING=1
_compose() {{
    printf '%s\\n' "$*" >> "{log}"
    case "$*" in
        "config --format json") printf '%s\\n' '{_DEFAULT_MCP_ENV_CFG}'; return 0 ;;
        "--profile redis config --format json") printf '%s\\n' '{compose_cfg}'; return 0 ;;
        "--profile redis ps -a --services") printf 'redis\\n'; return 0 ;;
        "--profile redis ps --status running --services")
            if [ "$REDIS_RUNNING" = "1" ]; then printf 'redis\\n'; fi
            return 0 ;;
        "build governance-mcp") return 0 ;;
        "--profile redis stop redis") REDIS_RUNNING=0; return 0 ;;
        run*--delete-keys-file*)
            cat >/dev/null
            printf '{{"requested":1,"deleted_from_redis":1}}\\n'
            return 0 ;;
        run*migrate_redis_to_postgres.py*)
            printf '{{"total_scanned":1,"total_migrated":1,"total_overwritten_conflicts":1,"total_pruned_pg_only_shadow":1,"processed_redis_keys":["session:s1"],"written_pg_keys":{{"oauth_state":[],"session_bindings":[],"onboard_pins":[],"identity_anchors":[],"provider_cooldowns":[]}}}}\\n'
            return 0 ;;
    esac
    return 0
}}
docker() {{
    if [ "$1" = "volume" ] && [ "$2" = "inspect" ] && [ "$3" = "unitares_pref_e2e_redis-data" ]; then
        printf '[{{"Name":"unitares_pref_e2e_redis-data","CreatedAt":"2026-12-28T01:00:00Z"}}]\\n'
        return 0
    fi
    return 1
}}

# Run 1: UNITARES_PREFER_REDIS_MIGRATION=1 completes Phase 1 + Phase 2 + stamp.
_migrate_legacy_redis_state
echo "RUN1_ROLLBACK_BLOCKED=$LEGACY_REDIS_ROLLBACK_BLOCKED"
echo "RUN1_PENDING_CUTOVER=$LEGACY_REDIS_PENDING_CUTOVER"
_finalize_legacy_redis_cutover

# Run 2 (subsequent update): stamp exists and redis is stopped -> skips cleanly!
unset UNITARES_PREFER_REDIS_MIGRATION
_migrate_legacy_redis_state
echo "RUN2_PENDING_CUTOVER=$LEGACY_REDIS_PENDING_CUTOVER"
'''
    out = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    assert "RUN1_ROLLBACK_BLOCKED=1" in out.stdout
    assert "RUN1_PENDING_CUTOVER=1" in out.stdout
    assert "1 conflict(s) overwritten, 1 PG-only shadow row(s) pruned" in out.stdout
    assert "RUN2_PENDING_CUTOVER=0" in out.stdout

    stamp = state_dir / "redis-retired-unitares_pref_e2e.stamp"
    pending = state_dir / "pending-redis-prune-unitares_pref_e2e.json"
    assert stamp.exists()
    assert not pending.exists()

    calls = log.read_text(encoding="utf-8").splitlines()
    phase1_runs = [c for c in calls if "migrate_redis_to_postgres.py" in c and "--json" in c]
    phase2_runs = [c for c in calls if "--delete-keys-file" in c]
    assert len(phase1_runs) == 1
    assert "--prefer-redis" in phase1_runs[0]
    assert "--delete-migrated" not in phase1_runs[0]
    assert len(phase2_runs) == 1
    assert any(c == "--profile redis stop redis" for c in calls)


def test_rolling_cutover_with_redis_attached_then_detach_uses_prefer_postgres_automatically(tmp_path):
    """Round-33 Codex [P1] #1 + Claude [P1] #1:
    1. First upgrade keeping REDIS_URL attached reconciles Redis -> PG once
       (aborting cleanly on shadow conflict until resolved, without pruning or
       stopping Redis), then writes pg-primary-reconciled-<project>.stamp.
    2. Second update while REDIS_URL stays attached skips reconciliation cleanly.
    3. Later update detaching Redis sees pg-primary-reconciled-<project>.stamp,
       automatically passes --prefer-postgres (preserving authoritative PG rows),
       prunes Redis in Phase 2, stops redis, and writes redis-retired stamp.
    4. Setting both UNITARES_PREFER_REDIS_MIGRATION=1 and
       UNITARES_PREFER_POSTGRES_MIGRATION=1 fails closed."""
    repo = tmp_path / "repo"
    state_dir = tmp_path / "state_rolling"
    (repo / "scripts" / "migration").mkdir(parents=True)
    (repo / "scripts" / "migration" / "migrate_redis_to_postgres.py").write_text("# stub\n")
    (repo / ".env").write_text("POSTGRES_DB=governance\nCOMPOSE_PROJECT_NAME=unitares_roll\n")

    attached_env_cfg = json.dumps(
        {"services": {"governance-mcp": {"environment": {"REDIS_URL": "redis://redis:6379/0", "REDIS_ENABLED": ""}}}},
        separators=(",", ":"),
    )
    compose_vol_cfg = json.dumps(
        {
            "name": "unitares_roll",
            "services": {
                "redis": {
                    "volumes": [{"type": "volume", "source": "redis-data", "target": "/data"}]
                }
            },
            "volumes": {"redis-data": {"name": "unitares_roll_redis-data"}},
        },
        separators=(",", ":"),
    )

    log1 = tmp_path / "step1_attached.log"
    log2 = tmp_path / "step2_attached_noop.log"
    log3 = tmp_path / "step3_detach.log"

    script = f'''
export UNITARES_STATE_DIR="{state_dir}"
unset REDIS_URL REDIS_ENABLED REDIS_SENTINEL_HOSTS UNITARES_PREFER_REDIS_MIGRATION UNITARES_PREFER_POSTGRES_MIGRATION
eval "$(sed -n '{_REDIS_HELPER_SED}' "{CLI}")"
_repo_root() {{ echo "{repo}"; }}
docker() {{
    if [ "$1" = "volume" ] && [ "$2" = "inspect" ] && [ "$3" = "unitares_roll_redis-data" ]; then
        printf '[{{"Name":"unitares_roll_redis-data","CreatedAt":"2026-12-28T02:00:00Z"}}]\\n'
        return 0
    fi
    return 1
}}

# 0. Mutual exclusion of env overrides fails closed.
UNITARES_PREFER_REDIS_MIGRATION=1 UNITARES_PREFER_POSTGRES_MIGRATION=1 _migrate_legacy_redis_state 2>/dev/null
echo "MUTEX_RC=$?"

# 1. First upgrade keeping REDIS_URL attached: reconciles once without pruning or stopping Redis!
CURRENT_LOG="{log1}"
CURRENT_ENV_CFG='{attached_env_cfg}'
REDIS_RUNNING=1
_compose() {{
    printf '%s\\n' "$*" >> "$CURRENT_LOG"
    case "$*" in
        "config --format json") printf '%s\\n' "$CURRENT_ENV_CFG"; return 0 ;;
        "--profile redis config --format json") printf '%s\\n' '{compose_vol_cfg}'; return 0 ;;
        "--profile redis ps -a --services") printf 'redis\\n'; return 0 ;;
        "--profile redis ps --status running --services")
            if [ "$REDIS_RUNNING" = "1" ]; then printf 'redis\\n'; fi
            return 0 ;;
        "build governance-mcp") return 0 ;;
        "--profile redis stop redis") REDIS_RUNNING=0; return 0 ;;
        run*--delete-keys-file*)
            cat >/dev/null
            printf '{{"requested":1,"deleted_from_redis":1}}\\n'
            return 0 ;;
        run*migrate_redis_to_postgres.py*)
            printf '{{"total_scanned":1,"total_migrated":1,"processed_redis_keys":["session:s1"],"written_pg_keys":{{"oauth_state":[],"session_bindings":["s1"],"onboard_pins":[],"identity_anchors":[],"provider_cooldowns":[]}}}}\\n'
            return 0 ;;
    esac
    return 0
}}
_migrate_legacy_redis_state
echo "STEP1_KEEP_ATTACHED=$LEGACY_REDIS_KEEP_ATTACHED"
_finalize_legacy_redis_cutover
echo "STEP1_REDIS_RUNNING=$REDIS_RUNNING"

# 2. Second update while REDIS_URL stays attached -> skips reconciliation cleanly!
CURRENT_LOG="{log2}"
_migrate_legacy_redis_state
echo "STEP2_PENDING=$LEGACY_REDIS_PENDING_CUTOVER"

# 3. Later update detaching Redis -> automatically passes --prefer-postgres, prunes & stops redis!
CURRENT_LOG="{log3}"
CURRENT_ENV_CFG='{_DEFAULT_MCP_ENV_CFG}'
_migrate_legacy_redis_state
echo "STEP3_KEEP_ATTACHED=$LEGACY_REDIS_KEEP_ATTACHED"
_finalize_legacy_redis_cutover
echo "STEP3_REDIS_RUNNING=$REDIS_RUNNING"
'''
    out = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    assert "MUTEX_RC=1" in out.stdout
    assert "STEP1_KEEP_ATTACHED=1" in out.stdout
    assert "STEP1_REDIS_RUNNING=1" in out.stdout
    assert "STEP2_PENDING=0" in out.stdout
    assert "STEP3_KEEP_ATTACHED=0" in out.stdout
    assert "STEP3_REDIS_RUNNING=0" in out.stdout

    reconciled_stamp = state_dir / "pg-primary-reconciled-unitares_roll.stamp"
    retired_stamp = state_dir / "redis-retired-unitares_roll.stamp"
    assert reconciled_stamp.is_file()
    assert retired_stamp.is_file()

    # Step 1 ran Phase 1 reconciliation WITHOUT --delete-keys-file and WITHOUT stopping redis!
    calls1 = log1.read_text(encoding="utf-8")
    assert "migrate_redis_to_postgres.py" in calls1
    assert "--delete-keys-file" not in calls1
    assert "stop redis" not in calls1

    # Step 2 skipped migration completely!
    calls2 = log2.read_text(encoding="utf-8")
    assert "migrate_redis_to_postgres.py" not in calls2

    # Step 3 auto-passed --prefer-postgres (never --prefer-redis!), pruned Redis, and stopped redis!
    calls3 = log3.read_text(encoding="utf-8").splitlines()
    step3_p1 = [c for c in calls3 if "migrate_redis_to_postgres.py" in c and "--json" in c]
    assert len(step3_p1) == 1
    assert "--prefer-postgres" in step3_p1[0]
    assert "--prefer-redis" not in step3_p1[0]
    assert any("--delete-keys-file" in c for c in calls3)
    assert any(c == "--profile redis stop redis" for c in calls3)
