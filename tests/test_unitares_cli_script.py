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

    # Isolate both agent_monitor_state and UNITARESMonitor persistence inside
    # the sacrificial server subprocess so it never writes into <repo>/data/agents.
    bootstrap = (
        "import runpy, sys; from pathlib import Path; "
        "from tests.helpers.agent_state_isolation import install_agent_state_isolation; "
        "install_agent_state_isolation(Path(sys.argv[1])); "
        "sys.argv = sys.argv[2:]; "
        "runpy.run_path(sys.argv[0], run_name='__main__')"
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", bootstrap, str(state_dir),
         str(REPO_ROOT / "src" / "mcp_server.py"),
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
    assert "Tools: 14/53" in result.stdout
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
        'case "$*" in *"config --format json"*)\n'
        '  proj="${COMPOSE_PROJECT_NAME:-}"\n'
        '  if [ -z "$proj" ]; then\n'
        '    prev=""\n'
        '    for a in "$@"; do\n'
        '      if [ "$prev" = "--project-directory" ]; then\n'
        '        proj=$(basename "$a" | tr "[:upper:]" "[:lower:]" | sed "s/[^a-z0-9_-]//g; s/^[^a-z0-9]*//")\n'
        '        break\n'
        '      fi\n'
        '      prev="$a"\n'
        '    done\n'
        '  fi\n'
        '  [ -n "$proj" ] || proj="unitares"\n'
        '  printf \'{"name":"%s","services":{"governance-mcp":{"environment":{}},"postgres-age":{"volumes":[{"type":"volume","source":"postgres-age-data","target":"/var/lib/postgresql"}]}},"volumes":{"postgres-age-data":{"name":"%s_postgres-age-data"}}}\\n\' "$proj" "$proj"\n'
        '  exit 0\n'
        ';; esac\n'
        'case "$*" in "volume inspect"*)\n'
        '  echo "Error response from daemon: no such volume" >&2\n'
        '  exit 1\n'
        ';; esac\n'
        'case "$*" in *"ps -a -q postgres-age"*)\n'
        f'  case "{services}" in *postgres-age*) echo "cid-pg" ;; esac\n'
        '  exit 0\n'
        ';; esac\n'
        'case "$*" in "inspect --format"*Mounts*)\n'
        '  proj="${COMPOSE_PROJECT_NAME:-unitares}"\n'
        '  printf \'{"Mounts":[{"Type":"volume","Name":"%s_postgres-age-data","Destination":"/var/lib/postgresql"}],"Config":{"Env":["PGDATA=/var/lib/postgresql/18/docker"]}}\\n\' "$proj"\n'
        '  exit 0\n'
        ';; esac\n'
        f"case \"$*\" in *\"ps -a --services\"*) printf '%s\\n' '{services}' ;; esac\n"
        'case "$*" in *"FROM pg_database WHERE datname"*) printf \'{"name":"governance","allow":true}\\n\'; exit 0 ;; esac\n'
        f"case \"$*\" in *\" stop \"*) exit {1 if stop_fails else 0} ;; esac\n"
        f"case \"$*\" in *\"ps --status running\"*) exit {1 if ps_fails else 0} ;; esac\n"
        "exit 0\n"
    )
    for f in bin_dir.iterdir():
        f.chmod(0o755)
    env = os.environ.copy()
    env["PATH"] = f"{bin_dir}:{env['PATH']}"
    env["UNITARES_STATE_DIR"] = str(tmp_path / "state")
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
    "/^_migration_db_url()/,/^}/p;"
    "/^_recover_same_target_migration_failure()/,/^}/p;"
    "/^_rollback_code()/,/^}/p;"
    "/^_redis_is_opted_in()/,/^}/p;"
    "/^_redis_endpoint_configured()/,/^}/p;"
    "/^_compose_uses_local_redis_service()/,/^}/p;"
    "/^_session_mirror_apply_disabled()/,/^}/p;"
    "/^_compose_effective_redis_env()/,/^}/p;"
    "/^_legacy_redis_pending_prune_file()/,/^}/p;"
    "/^_legacy_redis_retired_stamp_file()/,/^}/p;"
    "/^_pg_primary_reconciled_stamp_file()/,/^}/p;"
    "/^_db_pg_primary_reconciled()/,/^}/p;"
    "/^_db_set_pg_primary_reconciled()/,/^}/p;"
    "/^_db_clear_pg_primary_reconciled()/,/^}/p;"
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
        "exec -T postgres-age psql "*"core.runtime_state"*) printf 'absent\\n'; return 0 ;;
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
        "exec -T postgres-age psql "*"core.runtime_state"*) printf 'absent\\n'; return 0 ;;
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
        "exec -T postgres-age psql "*"core.runtime_state"*) printf 'absent\\n'; return 0 ;;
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
        "exec -T postgres-age psql "*"core.runtime_state"*) printf 'absent\\n'; return 0 ;;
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
        "exec -T postgres-age psql "*"core.runtime_state"*) printf 'absent\\n'; return 0 ;;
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
        "exec -T postgres-age psql "*"core.runtime_state"*) printf 'absent\\n'; return 0 ;;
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
        "exec -T postgres-age psql "*"core.runtime_state"*) printf 'absent\\n'; return 0 ;;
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
        "exec -T postgres-age psql "*"core.runtime_state"*) printf 'absent\\n'; return 0 ;;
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
        "exec -T postgres-age psql "*"core.runtime_state"*) printf 'absent\\n'; return 0 ;;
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
        "exec -T postgres-age psql "*"core.runtime_state"*) printf 'postgres_reconciled\\n'; return 0 ;;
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

    # (a) Confirmed pre-commit rollback:
    #     - exit 3 (generic pre-commit error, e.g. connectivity): allows rollback
    #       WITHOUT steering operator into UNITARES_PREFER_REDIS_MIGRATION=1.
    #     - exit 4 (live owner/shadow conflict): allows rollback AND emits
    #       UNITARES_PREFER_POSTGRES_MIGRATION=1 / UNITARES_PREFER_REDIS_MIGRATION=1 guidance.
    fail_script = f'''
export UNITARES_STATE_DIR="{state_dir}"
eval "$(sed -n '{_REDIS_HELPER_SED}' "{CLI}")"
_repo_root() {{ echo "{repo}"; }}
_compose() {{
    printf '%s\\n' "$*" >> "{log}"
    case "$*" in
        "config --format json") printf '%s\\n' '{_DEFAULT_MCP_ENV_CFG}'; return 0 ;;
        "exec -T postgres-age psql "*"core.runtime_state"*) printf 'absent\\n'; return 0 ;;
        "--profile redis ps -a --services") printf 'redis\\n'; return 0 ;;
        "--profile redis ps --status running --services") printf 'redis\\n'; return 0 ;;
        run*migrate_redis_to_postgres.py*) echo "boom pre-commit connectivity" >&2; return 3 ;;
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
    assert "UNITARES_PREFER_REDIS_MIGRATION" not in fail.stderr
    assert "UNITARES_PREFER_POSTGRES_MIGRATION" not in fail.stderr
    assert "--profile redis stop redis" not in log.read_text()

    conflict_script = fail_script.replace(
        'echo "boom pre-commit connectivity" >&2; return 3',
        'echo "owner conflict" >&2; return 4',
    )
    conflict = subprocess.run(["bash", "-c", conflict_script], capture_output=True, text=True, timeout=30)
    assert "RC=1 BLOCKED=0" in conflict.stdout
    assert "live owner/shadow conflict" in conflict.stderr
    assert "UNITARES_PREFER_POSTGRES_MIGRATION=1 unitares update" in conflict.stderr
    assert "UNITARES_PREFER_REDIS_MIGRATION=1 unitares update" in conflict.stderr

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
        "exec -T postgres-age psql "*"core.runtime_state"*) printf 'absent\\n'; return 0 ;;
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
        (False, {"services": {"governance-mcp": {"environment": {"UNITARES_SESSION_MIRROR_APPLY": "0", "REDIS_URL": "redis://redis:6379/0"}}}}),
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
        "exec -T postgres-age psql "*"core.runtime_state"*)
            printf '%s\\n' '{"postgres_reconciled" if needs_stamp else "absent"}'
            return 0 ;;
        "--profile redis config --format json")
            printf '{{"name":"repo","services":{{"redis":{{}}}},"volumes":{{}}}}\\n'
            return 0 ;;
    esac
    return 0
}}
_migrate_legacy_redis_state
'''
        opt = subprocess.run(["bash", "-c", opt_script], capture_output=True, text=True, timeout=30)
        assert opt.returncode == 0, opt.stderr
        assert "migrate_redis_to_postgres.py" not in opt_log.read_text()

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
        "exec -T postgres-age psql "*"core.runtime_state"*) printf 'absent\\n'; return 0 ;;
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
        "exec -T postgres-age psql "*"core.runtime_state"*) printf 'absent\\n'; return 0 ;;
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
        "exec -T postgres-age psql "*"core.runtime_state"*) printf 'absent\\n'; return 0 ;;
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
        "exec -T postgres-age psql "*"core.runtime_state"*) printf 'absent\\n'; return 0 ;;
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
        "exec -T postgres-age psql "*"core.runtime_state"*) printf 'absent\\n'; return 0 ;;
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
        "exec -T postgres-age psql "*"core.runtime_state"*) printf 'absent\\n'; return 0 ;;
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
        "exec -T postgres-age psql "*"core.runtime_state"*) printf 'absent\\n'; return 0 ;;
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
        "exec -T postgres-age psql "*"core.runtime_state"*) printf 'absent\\n'; return 0 ;;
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
        "exec -T postgres-age psql "*"core.runtime_state"*) printf 'absent\\n'; return 0 ;;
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
        "exec -T postgres-age psql "*"core.runtime_state"*) printf 'absent\\n'; return 0 ;;
        "--profile redis ps -a --services") printf 'redis\\n'; return 0 ;;
        "--profile redis ps --status running --services") printf 'redis\\n'; return 0 ;;
        "build governance-mcp") return 0 ;;
        run*migrate_redis_to_postgres.py*)
            echo "warning: owner conflict in session_bindings" >&2
            return 4 ;;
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
PG_MARKER="absent"
_compose() {{
    printf '%s\\n' "$*" >> "{log}"
    case "$*" in
        "config --format json") printf '%s\\n' '{_DEFAULT_MCP_ENV_CFG}'; return 0 ;;
        "--profile redis config --format json") printf '%s\\n' '{compose_cfg}'; return 0 ;;
        "exec -T postgres-age psql "*"core.runtime_state"*) printf '%s\\n' "$PG_MARKER"; return 0 ;;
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
            PG_MARKER="postgres_reconciled"
            printf '{{"total_scanned":1,"total_migrated":1,"total_overwritten_conflicts":1,"total_pruned_pg_only_shadow":1,"reconciled_marker_written":true,"processed_redis_keys":["session:s1"],"written_pg_keys":{{"oauth_state":[],"session_bindings":[],"onboard_pins":[],"identity_anchors":[],"provider_cooldowns":[]}}}}\\n'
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

# Run 1: UNITARES_PREFER_REDIS_MIGRATION=1 does NOT block pre-start rollback (Round-37 Claude [P3] #2),
# trips fence at _mark_legacy_redis_cutover_started, then completes Phase 2 + stamp.
_migrate_legacy_redis_state
echo "RUN1_PRE_START_BLOCKED=$LEGACY_REDIS_ROLLBACK_BLOCKED"
echo "RUN1_PENDING_CUTOVER=$LEGACY_REDIS_PENDING_CUTOVER"
_mark_legacy_redis_cutover_started
echo "RUN1_POST_START_BLOCKED=$LEGACY_REDIS_ROLLBACK_BLOCKED"
_finalize_legacy_redis_cutover

# Run 2 (subsequent update): stamp exists and redis is stopped -> skips cleanly!
unset UNITARES_PREFER_REDIS_MIGRATION
_migrate_legacy_redis_state
echo "RUN2_PENDING_CUTOVER=$LEGACY_REDIS_PENDING_CUTOVER"
'''
    out = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    assert "RUN1_PRE_START_BLOCKED=0" in out.stdout
    assert "RUN1_POST_START_BLOCKED=1" in out.stdout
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
PG_MARKER="absent"
_compose() {{
    printf '%s\\n' "$*" >> "$CURRENT_LOG"
    case "$*" in
        "config --format json") printf '%s\\n' "$CURRENT_ENV_CFG"; return 0 ;;
        "--profile redis config --format json") printf '%s\\n' '{compose_vol_cfg}'; return 0 ;;
        "exec -T postgres-age psql "*"core.runtime_state"*) printf '%s\\n' "$PG_MARKER"; return 0 ;;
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
            PG_MARKER="postgres_reconciled"
            printf '{{"total_scanned":1,"total_migrated":1,"reconciled_marker_written":true,"processed_redis_keys":["session:s1"],"written_pg_keys":{{"oauth_state":[],"session_bindings":["s1"],"onboard_pins":[],"identity_anchors":[],"provider_cooldowns":[]}}}}\\n'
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


def test_rollback_to_redis_primary_invalidates_pg_reconciled_stamp_and_rereconciles(tmp_path):
    """Round-34 Codex [P1]: updating in Redis-primary rollback mode
    (UNITARES_SESSION_MIRROR_APPLY=0 + Redis) must invalidate BOTH
    redis-retired and pg-primary-reconciled stamps so returning to PG-primary
    later re-reconciles Redis -> PG instead of skipping."""
    repo = tmp_path / "repo"
    state_dir = tmp_path / "state_rb_stamp"
    (repo / "scripts" / "migration").mkdir(parents=True)
    (repo / "scripts" / "migration" / "migrate_redis_to_postgres.py").write_text("# stub\n")
    (repo / ".env").write_text("POSTGRES_DB=governance\nCOMPOSE_PROJECT_NAME=unitares_rb_stamp\n")

    rollback_env_cfg = json.dumps(
        {
            "services": {
                "governance-mcp": {
                    "environment": {
                        "REDIS_URL": "redis://redis:6379/0",
                        "REDIS_ENABLED": "",
                        "UNITARES_SESSION_MIRROR_APPLY": "0",
                    }
                }
            }
        },
        separators=(",", ":"),
    )
    attached_pg_primary_cfg = json.dumps(
        {
            "services": {
                "governance-mcp": {
                    "environment": {
                        "REDIS_URL": "redis://redis:6379/0",
                        "REDIS_ENABLED": "",
                        "UNITARES_SESSION_MIRROR_APPLY": "",
                    }
                }
            }
        },
        separators=(",", ":"),
    )
    log_restore = tmp_path / "restore.log"

    state_dir.mkdir(parents=True)
    reconciled_stamp = state_dir / "pg-primary-reconciled-unitares_rb_stamp.stamp"
    retired_stamp = state_dir / "redis-retired-unitares_rb_stamp.stamp"
    reconciled_stamp.write_text("reconciled\n")
    retired_stamp.write_text("vol|old|2026-12-28T00:00:00Z\n")

    script = f'''
export UNITARES_STATE_DIR="{state_dir}"
unset REDIS_URL REDIS_ENABLED REDIS_SENTINEL_HOSTS UNITARES_PREFER_REDIS_MIGRATION UNITARES_PREFER_POSTGRES_MIGRATION
eval "$(sed -n '{_REDIS_HELPER_SED}' "{CLI}")"
_repo_root() {{ echo "{repo}"; }}

# 1. Update in rollback mode (APPLY=0 + Redis) -> removes PG marker + BOTH stamps!
CURRENT_ENV_CFG='{rollback_env_cfg}'
PG_MARKER="postgres_reconciled"
_compose() {{
    case "$*" in
        "config --format json") printf '%s\\n' "$CURRENT_ENV_CFG"; return 0 ;;
        "exec -T postgres-age psql "*"DELETE FROM core.runtime_state"*) PG_MARKER="absent"; return 0 ;;
        "exec -T postgres-age psql "*"core.runtime_state"*) printf '%s\\n' "$PG_MARKER"; return 0 ;;
    esac
    return 0
}}
_migrate_legacy_redis_state
echo "AFTER_RB_RECONCILED=$( [ -f "{reconciled_stamp}" ] && echo present || echo absent )"
echo "AFTER_RB_RETIRED=$( [ -f "{retired_stamp}" ] && echo present || echo absent )"
echo "AFTER_RB_PG_MARKER=$PG_MARKER"

# 2. Return to PG-primary (APPLY=1 + Redis) -> re-reconciles Redis -> PG!
CURRENT_ENV_CFG='{attached_pg_primary_cfg}'
_compose() {{
    printf '%s\\n' "$*" >> "{log_restore}"
    case "$*" in
        "config --format json") printf '%s\\n' "$CURRENT_ENV_CFG"; return 0 ;;
        "--profile redis config --format json")
            printf '{{"name":"unitares_rb_stamp","services":{{"redis":{{}}}},"volumes":{{}}}}\\n'
            return 0 ;;
        "exec -T postgres-age psql "*"core.runtime_state"*) printf '%s\\n' "$PG_MARKER"; return 0 ;;
        "--profile redis ps -a --services") printf 'redis\\n'; return 0 ;;
        "--profile redis ps --status running --services") printf 'redis\\n'; return 0 ;;
        "build governance-mcp") return 0 ;;
        run*migrate_redis_to_postgres.py*)
            PG_MARKER="postgres_reconciled"
            printf '{{"total_scanned":1,"total_migrated":1,"reconciled_marker_written":true,"processed_redis_keys":["session:s1"],"written_pg_keys":{{"oauth_state":[],"session_bindings":["s1"],"onboard_pins":[],"identity_anchors":[],"provider_cooldowns":[]}}}}\\n'
            return 0 ;;
    esac
    return 0
}}
_migrate_legacy_redis_state
echo "RESTORE_KEEP_ATTACHED=$LEGACY_REDIS_KEEP_ATTACHED"
_finalize_legacy_redis_cutover
echo "AFTER_RESTORE_RECONCILED=$( [ -f "{reconciled_stamp}" ] && echo present || echo absent )"
'''
    out = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    assert "AFTER_RB_RECONCILED=absent" in out.stdout
    assert "AFTER_RB_RETIRED=absent" in out.stdout
    assert "RESTORE_KEEP_ATTACHED=1" in out.stdout
    assert "AFTER_RESTORE_RECONCILED=present" in out.stdout
    assert "migrate_redis_to_postgres.py" in log_restore.read_text(encoding="utf-8")


def test_fresh_pg_primary_start_stamps_reconciled_so_later_redis_opt_in_and_detach_succeed(tmp_path):
    """Round-34 Claude [P2] #2: fresh `unitares start` with no Redis container
    or storage writes pg-primary-reconciled-<project>.stamp so later opting
    into Redis (update is a clean no-op) and later detaching Redis (update
    auto-selects --prefer-postgres) never fail with false pg_only_shadow."""
    repo = tmp_path / "repo"
    state_dir = tmp_path / "state_fresh_start"
    (repo / "scripts" / "migration").mkdir(parents=True)
    (repo / "scripts" / "migration" / "migrate_redis_to_postgres.py").write_text("# stub\n")
    (repo / ".env").write_text("POSTGRES_DB=governance\nCOMPOSE_PROJECT_NAME=unitares_fresh\n")

    attached_env_cfg = json.dumps(
        {
            "services": {
                "governance-mcp": {
                    "environment": {
                        "REDIS_URL": "redis://redis:6379/0",
                        "REDIS_ENABLED": "",
                        "UNITARES_SESSION_MIRROR_APPLY": "",
                    }
                }
            }
        },
        separators=(",", ":"),
    )
    empty_vol_cfg = json.dumps(
        {"name": "unitares_fresh", "services": {"redis": {}}, "volumes": {}},
        separators=(",", ":"),
    )
    log_optin = tmp_path / "optin.log"
    log_detach = tmp_path / "detach.log"

    cmd_start_sed = f"/^cmd_start()/,/^}}/p;{_REDIS_HELPER_SED}"
    script = f'''
export UNITARES_STATE_DIR="{state_dir}"
unset REDIS_URL REDIS_ENABLED REDIS_SENTINEL_HOSTS UNITARES_PREFER_REDIS_MIGRATION UNITARES_PREFER_POSTGRES_MIGRATION
eval "$(sed -n '{cmd_start_sed}' "{CLI}")"
_repo_root() {{ echo "{repo}"; }}
_has_homebrew_option() {{ return 1; }}
_is_homebrew_package() {{ return 1; }}
_require_compose_install() {{ return 0; }}
_guard_postgres_age_before_up() {{ return 0; }}
_db_has_age_extension() {{ echo "f"; }}
_db_has_age_preload() {{ echo "f"; }}
_container_postgres_mounts_match_config() {{ return 0; }}
_mark_age_free() {{ :; }}
_clear_age_free_marker() {{ :; }}

# 1. Fresh `unitares start` with no Redis container or storage -> writes PG marker + host stamp!
CURRENT_ENV_CFG='{_DEFAULT_MCP_ENV_CFG}'
REDIS_PRESENT=0
PG_MARKER="absent"
_compose() {{
    case "$*" in
        "up -d --wait"*) return 0 ;;
        "config --format json") printf '%s\\n' "$CURRENT_ENV_CFG"; return 0 ;;
        "--profile redis config --format json") printf '%s\\n' '{empty_vol_cfg}'; return 0 ;;
        "exec -T postgres-age psql "*"INSERT INTO core.runtime_state"*) PG_MARKER="postgres_reconciled"; return 0 ;;
        "exec -T postgres-age psql "*"core.runtime_state"*) printf '%s\\n' "$PG_MARKER"; return 0 ;;
        "--profile redis ps -a --services")
            if [ "$REDIS_PRESENT" = "1" ]; then printf 'redis\\n'; fi
            return 0 ;;
    esac
    return 0
}}
cmd_start
STAMP="{state_dir}/pg-primary-reconciled-unitares_fresh.stamp"
echo "AFTER_FRESH_START=$( [ -f "$STAMP" ] && echo present || echo absent )"

# 2. Later opt into Redis and update -> skips reconciliation cleanly (PG already primary)!
CURRENT_ENV_CFG='{attached_env_cfg}'
REDIS_PRESENT=1
_compose() {{
    printf '%s\\n' "$*" >> "{log_optin}"
    case "$*" in
        "config --format json") printf '%s\\n' "$CURRENT_ENV_CFG"; return 0 ;;
        "--profile redis config --format json") printf '%s\\n' '{empty_vol_cfg}'; return 0 ;;
        "exec -T postgres-age psql "*"core.runtime_state"*) printf '%s\\n' "$PG_MARKER"; return 0 ;;
    esac
    return 0
}}
_migrate_legacy_redis_state
echo "OPTIN_PENDING=$LEGACY_REDIS_PENDING_CUTOVER"

# 3. Later detach Redis and update -> auto-passes --prefer-postgres!
CURRENT_ENV_CFG='{_DEFAULT_MCP_ENV_CFG}'
_compose() {{
    printf '%s\\n' "$*" >> "{log_detach}"
    case "$*" in
        "config --format json") printf '%s\\n' "$CURRENT_ENV_CFG"; return 0 ;;
        "--profile redis config --format json") printf '%s\\n' '{empty_vol_cfg}'; return 0 ;;
        "exec -T postgres-age psql "*"core.runtime_state"*) printf '%s\\n' "$PG_MARKER"; return 0 ;;
        "--profile redis ps -a --services") printf 'redis\\n'; return 0 ;;
        "--profile redis ps --status running --services") printf 'redis\\n'; return 0 ;;
        "build governance-mcp") return 0 ;;
        run*--delete-keys-file*)
            cat >/dev/null
            printf '{{"requested":1,"deleted_from_redis":1}}\\n'
            return 0 ;;
        run*migrate_redis_to_postgres.py*)
            printf '{{"total_scanned":1,"total_migrated":0,"processed_redis_keys":["session:s1"],"written_pg_keys":{{"oauth_state":[],"session_bindings":[],"onboard_pins":[],"identity_anchors":[],"provider_cooldowns":[]}}}}\\n'
            return 0 ;;
    esac
    return 0
}}
_migrate_legacy_redis_state
_finalize_legacy_redis_cutover
'''
    out = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    assert "AFTER_FRESH_START=present" in out.stdout
    assert "OPTIN_PENDING=0" in out.stdout
    assert "migrate_redis_to_postgres.py" not in log_optin.read_text(encoding="utf-8")

    detach_calls = log_detach.read_text(encoding="utf-8").splitlines()
    p1 = [c for c in detach_calls if "migrate_redis_to_postgres.py" in c and "--json" in c]
    assert len(p1) == 1
    assert "--prefer-postgres" in p1[0]
    assert "--prefer-redis" not in p1[0]


def test_keep_attached_migration_uses_effective_compose_override_redis_endpoint(tmp_path):
    """Round-34 Codex [P2]: when REDIS_URL (or REDIS_SENTINEL_HOSTS /
    REDIS_SENTINEL_MASTER) is configured solely in docker-compose.override.yml
    (not in .env), _migrate_legacy_redis_state must extract the effective
    governance-mcp environment from `docker compose config --format json` and
    pass it to migrate_redis_to_postgres.py instead of hardcoded redis://redis:6379/0."""
    repo = tmp_path / "repo"
    (repo / "scripts" / "migration").mkdir(parents=True)
    (repo / "scripts" / "migration" / "migrate_redis_to_postgres.py").write_text("# stub\n")
    # Note: .env intentionally has NO REDIS_URL or REDIS_SENTINEL_HOSTS!
    (repo / ".env").write_text("POSTGRES_DB=governance\nCOMPOSE_PROJECT_NAME=unitares_ov_redis\n")
    (repo / "docker-compose.override.yml").write_text(
        "services:\n  governance-mcp:\n    environment:\n"
        "      REDIS_URL: redis://external-redis:6380/2\n"
    )

    # Case A: external REDIS_URL defined solely in docker-compose.override.yml.
    state_url = tmp_path / "state_override_url"
    log_url = tmp_path / "override_url.log"
    override_url_cfg = json.dumps(
        {
            "services": {
                "governance-mcp": {
                    "environment": {
                        "REDIS_URL": "redis://external-redis:6380/2",
                        "REDIS_ENABLED": "",
                        "REDIS_SENTINEL_HOSTS": "",
                        "UNITARES_SESSION_MIRROR_APPLY": "",
                    }
                }
            }
        },
        separators=(",", ":"),
    )

    # Case B: Sentinel-only defined solely in docker-compose.override.yml.
    state_sentinel = tmp_path / "state_override_sentinel"
    log_sentinel = tmp_path / "override_sentinel.log"
    override_sentinel_cfg = json.dumps(
        {
            "services": {
                "governance-mcp": {
                    "environment": {
                        "REDIS_URL": "",
                        "REDIS_ENABLED": "",
                        "REDIS_SENTINEL_HOSTS": "sentinel1:26379,sentinel2:26379",
                        "REDIS_SENTINEL_MASTER": "unitares-ha",
                        "UNITARES_SESSION_MIRROR_APPLY": "",
                    }
                }
            }
        },
        separators=(",", ":"),
    )

    for state_dir, log_file, cfg_json in (
        (state_url, log_url, override_url_cfg),
        (state_sentinel, log_sentinel, override_sentinel_cfg),
    ):
        script = f'''
export UNITARES_STATE_DIR="{state_dir}"
unset REDIS_URL REDIS_ENABLED REDIS_SENTINEL_HOSTS REDIS_SENTINEL_MASTER
eval "$(sed -n '{_REDIS_HELPER_SED}' "{CLI}")"
_repo_root() {{ echo "{repo}"; }}
_compose() {{
    printf '%s\\n' "$*" >> "{log_file}"
    case "$*" in
        "config --format json") printf '%s\\n' '{cfg_json}'; return 0 ;;
        "exec -T postgres-age psql "*"core.runtime_state"*) printf 'absent\\n'; return 0 ;;
        "--profile redis ps -a --services") return 0 ;;
        "build governance-mcp") return 0 ;;
        run*migrate_redis_to_postgres.py*)
            printf '{{"total_scanned":1,"total_migrated":1,"processed_redis_keys":["session:s1"],"written_pg_keys":{{"oauth_state":[],"session_bindings":["s1"],"onboard_pins":[],"identity_anchors":[],"provider_cooldowns":[]}}}}\\n'
            return 0 ;;
    esac
    return 0
}}
_migrate_legacy_redis_state
'''
        res = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=30)
        assert res.returncode == 0, res.stderr

    url_runs = [
        line for line in log_url.read_text(encoding="utf-8").splitlines()
        if "migrate_redis_to_postgres.py" in line
    ]
    assert len(url_runs) == 1
    assert "--redis-url redis://external-redis:6380/2" in url_runs[0]
    assert "-e REDIS_URL=redis://external-redis:6380/2" in url_runs[0]
    assert "redis://redis:6379/0" not in url_runs[0]

    sentinel_runs = [
        line for line in log_sentinel.read_text(encoding="utf-8").splitlines()
        if "migrate_redis_to_postgres.py" in line
    ]
    assert len(sentinel_runs) == 1
    assert "-e REDIS_SENTINEL_HOSTS=sentinel1:26379,sentinel2:26379" in sentinel_runs[0]
    assert "-e REDIS_SENTINEL_MASTER=unitares-ha" in sentinel_runs[0]
    assert "redis://redis:6379/0" not in sentinel_runs[0]


def test_zero_row_keep_attached_migration_still_fences_rollback_on_up_failure(tmp_path):
    """Round-35 Codex [P1]: when keep_attached=1 and Phase-1 migration copies
    0 rows (so LEGACY_REDIS_KEYS_FILE is empty, while LEGACY_REDIS_PENDING_CUTOVER=1),
    _build_and_start_updated_stack() MUST still build first, trip
    _mark_legacy_redis_cutover_started BEFORE 'compose up', and refuse
    automatic rollback if 'compose up --wait' fails."""
    repo = tmp_path / "repo"
    state_dir = tmp_path / "state_zero_row_fence"
    (repo / "scripts" / "migration").mkdir(parents=True)
    (repo / "scripts" / "migration" / "migrate_redis_to_postgres.py").write_text("# stub\n")
    (repo / ".env").write_text("POSTGRES_DB=governance\nCOMPOSE_PROJECT_NAME=unitares_zero_fence\n")
    log = tmp_path / "zero_fence.log"

    attached_cfg = json.dumps(
        {
            "services": {
                "governance-mcp": {
                    "environment": {
                        "REDIS_URL": "redis://redis:6379/0",
                        "REDIS_ENABLED": "",
                        "REDIS_SENTINEL_HOSTS": "",
                        "UNITARES_SESSION_MIRROR_APPLY": "",
                    }
                }
            }
        },
        separators=(",", ":"),
    )

    script = f'''
export UNITARES_STATE_DIR="{state_dir}"
unset REDIS_URL REDIS_ENABLED REDIS_SENTINEL_HOSTS UNITARES_PREFER_REDIS_MIGRATION UNITARES_PREFER_POSTGRES_MIGRATION
eval "$(sed -n '{_REDIS_HELPER_SED}' "{CLI}")"
_repo_root() {{ echo "{repo}"; }}
_dialectic_frontier_advanced() {{ return 1; }}
_backup_hint() {{ :; }}
git() {{ printf 'GIT_CALLED:%s\\n' "$*" >> "{log}"; return 0; }}
_compose() {{
    printf '%s\\n' "$*" >> "{log}"
    case "$*" in
        "config --format json") printf '%s\\n' '{attached_cfg}'; return 0 ;;
        "exec -T postgres-age psql "*"core.runtime_state"*) printf 'absent\\n'; return 0 ;;
        "--profile redis ps -a --services") printf 'redis\\n'; return 0 ;;
        "--profile redis ps --status running --services") printf 'redis\\n'; return 0 ;;
        "build governance-mcp") return 0 ;;
        "build") return 0 ;;
        "--profile redis up -d --no-build --wait") return 1 ;;
        "up -d --no-build --wait") return 1 ;;
        run*migrate_redis_to_postgres.py*)
            printf '{{"total_scanned":1,"total_migrated":0,"processed_redis_keys":["session:s1"],"written_pg_keys":{{"oauth_state":[],"session_bindings":[],"onboard_pins":[],"identity_anchors":[],"provider_cooldowns":[]}}}}\\n'
            return 0 ;;
    esac
    return 0
}}
_migrate_legacy_redis_state
echo "AFTER_P1_KEYS_FILE=[$LEGACY_REDIS_KEYS_FILE] PENDING=$LEGACY_REDIS_PENDING_CUTOVER KEEP=$LEGACY_REDIS_KEEP_ATTACHED"
if ! _build_and_start_updated_stack; then
    echo "AFTER_UP_FAIL_BLOCKED=$LEGACY_REDIS_ROLLBACK_BLOCKED"
    if [ "${{LEGACY_REDIS_ROLLBACK_BLOCKED:-0}}" = "1" ]; then
        _refuse_legacy_redis_rollback "v5.3.0" || true
    else
        _rollback_code "{repo}" "v5.2.0" "deadbeef" "v5.3.0" || true
    fi
fi
'''
    out = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    assert "AFTER_P1_KEYS_FILE=[] PENDING=1 KEEP=1" in out.stdout
    assert "AFTER_UP_FAIL_BLOCKED=1" in out.stdout
    assert "REFUSING automatic code rollback" in out.stderr
    calls = log.read_text(encoding="utf-8")
    assert "\nbuild\n" in f"\n{calls}"
    assert "--profile redis up -d --no-build --wait" in calls
    assert "stop governance-mcp lease-plane" in calls
    assert "GIT_CALLED" not in calls


def test_cmd_start_pg_reconciled_stamp_fresh_with_redis_non_fresh_and_apply_disabled(tmp_path):
    """Round-36 Claude [P2] #2:
    1. Brand-new fresh `cmd_start` WITH optional Redis opted in + APPLY=1
       (no pre-existing governance-mcp/redis containers or Redis storage before
       `compose up`) writes pg-primary-reconciled-<project>.stamp so a subsequent
       `unitares update` with Redis attached skips strict migration cleanly.
    2. Non-fresh `cmd_start` (pre-existing redis or governance-mcp container
       before `compose up`) with Redis opted in does NOT forge the stamp.
    3. `cmd_start` with UNITARES_SESSION_MIRROR_APPLY=0 clears an existing
       pg-primary-reconciled-<project>.stamp."""
    repo = tmp_path / "repo"
    (repo / "scripts" / "migration").mkdir(parents=True)
    (repo / "scripts" / "migration" / "migrate_redis_to_postgres.py").write_text("# stub\n")
    (repo / ".env").write_text("POSTGRES_DB=governance\nCOMPOSE_PROJECT_NAME=unitares_start_st\n")

    attached_pg_cfg = json.dumps(
        {
            "services": {
                "governance-mcp": {
                    "environment": {
                        "REDIS_URL": "redis://redis:6379/0",
                        "REDIS_ENABLED": "",
                        "UNITARES_SESSION_MIRROR_APPLY": "",
                    }
                }
            }
        },
        separators=(",", ":"),
    )
    rollback_apply0_cfg = json.dumps(
        {
            "services": {
                "governance-mcp": {
                    "environment": {
                        "REDIS_URL": "redis://redis:6379/0",
                        "REDIS_ENABLED": "",
                        "UNITARES_SESSION_MIRROR_APPLY": "0",
                    }
                }
            }
        },
        separators=(",", ":"),
    )
    empty_vol_cfg = json.dumps(
        {"name": "unitares_start_st", "services": {"redis": {}}, "volumes": {}},
        separators=(",", ":"),
    )

    cmd_start_sed = f"/^cmd_start()/,/^}}/p;{_REDIS_HELPER_SED}"

    # 1. Fresh stack with Redis opted in + APPLY=1 -> stamps pg-primary-reconciled;
    #    subsequent _migrate_legacy_redis_state with Redis attached is a clean no-op!
    state_fresh = tmp_path / "state_fresh_redis"
    log_upd = tmp_path / "upd_after_fresh.log"
    s1 = f'''
export UNITARES_STATE_DIR="{state_fresh}"
unset REDIS_URL REDIS_ENABLED REDIS_SENTINEL_HOSTS
eval "$(sed -n '{cmd_start_sed}' "{CLI}")"
_repo_root() {{ echo "{repo}"; }}
_has_homebrew_option() {{ return 1; }}
_is_homebrew_package() {{ return 1; }}
_require_compose_install() {{ return 0; }}
_guard_postgres_age_before_up() {{ return 0; }}
_db_has_age_extension() {{ echo "f"; }}
_db_has_age_preload() {{ echo "f"; }}
_container_postgres_mounts_match_config() {{ return 0; }}
_mark_age_free() {{ :; }}
_clear_age_free_marker() {{ :; }}

UP_DONE=0
PG_MARKER="absent"
_compose() {{
    case "$*" in
        "--profile redis up -d --wait"*|"up -d --wait"*) UP_DONE=1; return 0 ;;
        "config --format json") printf '%s\\n' '{attached_pg_cfg}'; return 0 ;;
        "--profile redis config --format json") printf '%s\\n' '{empty_vol_cfg}'; return 0 ;;
        "exec -T postgres-age psql "*"INSERT INTO core.runtime_state"*) PG_MARKER="postgres_reconciled"; return 0 ;;
        "exec -T postgres-age psql "*"core.runtime_state"*) printf '%s\\n' "$PG_MARKER"; return 0 ;;
        "--profile redis ps -a --services")
            if [ "$UP_DONE" = "1" ]; then printf 'governance-mcp\\nredis\\n'; fi
            return 0 ;;
    esac
    return 0
}}
cmd_start
STAMP="{state_fresh}/pg-primary-reconciled-unitares_start_st.stamp"
echo "FRESH_REDIS_STAMP=$( [ -f "$STAMP" ] && echo present || echo absent )"

_compose() {{
    printf '%s\\n' "$*" >> "{log_upd}"
    case "$*" in
        "config --format json") printf '%s\\n' '{attached_pg_cfg}'; return 0 ;;
        "--profile redis config --format json") printf '%s\\n' '{empty_vol_cfg}'; return 0 ;;
        "exec -T postgres-age psql "*"core.runtime_state"*) printf '%s\\n' "$PG_MARKER"; return 0 ;;
    esac
    return 0
}}
_migrate_legacy_redis_state
echo "NEXT_UPDATE_PENDING=$LEGACY_REDIS_PENDING_CUTOVER"
'''
    r1 = subprocess.run(["bash", "-c", s1], capture_output=True, text=True, timeout=30)
    assert r1.returncode == 0, r1.stderr
    assert "FRESH_REDIS_STAMP=present" in r1.stdout
    assert "NEXT_UPDATE_PENDING=0" in r1.stdout
    assert "migrate_redis_to_postgres.py" not in log_upd.read_text(encoding="utf-8")

    # 2. Non-fresh stack (pre-existing redis or governance-mcp container) with Redis opted in
    #    must refuse start (unreconciled) and NOT forge pg-primary-reconciled stamp!
    for pre_service in ("redis", "governance-mcp"):
        state_nf = tmp_path / f"state_nonfresh_{pre_service}"
        s2 = f'''
export UNITARES_STATE_DIR="{state_nf}"
unset REDIS_URL REDIS_ENABLED REDIS_SENTINEL_HOSTS
eval "$(sed -n '{cmd_start_sed}' "{CLI}")"
_repo_root() {{ echo "{repo}"; }}
_has_homebrew_option() {{ return 1; }}
_is_homebrew_package() {{ return 1; }}
_require_compose_install() {{ return 0; }}
_guard_postgres_age_before_up() {{ return 0; }}
_db_has_age_extension() {{ echo "f"; }}
_db_has_age_preload() {{ echo "f"; }}
_container_postgres_mounts_match_config() {{ return 0; }}
_mark_age_free() {{ :; }}
_clear_age_free_marker() {{ :; }}
_compose() {{
    case "$*" in
        "up -d --wait"*) return 0 ;;
        "config --format json") printf '%s\\n' '{attached_pg_cfg}'; return 0 ;;
        "--profile redis config --format json") printf '%s\\n' '{empty_vol_cfg}'; return 0 ;;
        "exec -T postgres-age psql "*"core.runtime_state"*) printf 'absent\\n'; return 0 ;;
        "--profile redis ps -a --services") printf '%s\\n' '{pre_service}'; return 0 ;;
    esac
    return 0
}}
cmd_start
echo "NONFRESH_RC=$?"
STAMP="{state_nf}/pg-primary-reconciled-unitares_start_st.stamp"
echo "NONFRESH_STAMP=$( [ -f "$STAMP" ] && echo present || echo absent )"
'''
        r2 = subprocess.run(["bash", "-c", s2], capture_output=True, text=True, timeout=30)
        assert r2.returncode == 0, r2.stderr
        assert "NONFRESH_RC=1" in r2.stdout
        assert "NONFRESH_STAMP=absent" in r2.stdout

    # 3. cmd_start with UNITARES_SESSION_MIRROR_APPLY=0 clears an existing stamp!
    state_rb = tmp_path / "state_start_apply0"
    state_rb.mkdir(parents=True)
    rb_stamp = state_rb / "pg-primary-reconciled-unitares_start_st.stamp"
    rb_stamp.write_text("reconciled\n")
    s3 = f'''
export UNITARES_STATE_DIR="{state_rb}"
unset REDIS_URL REDIS_ENABLED REDIS_SENTINEL_HOSTS
eval "$(sed -n '{cmd_start_sed}' "{CLI}")"
_repo_root() {{ echo "{repo}"; }}
_has_homebrew_option() {{ return 1; }}
_is_homebrew_package() {{ return 1; }}
_require_compose_install() {{ return 0; }}
_guard_postgres_age_before_up() {{ return 0; }}
_db_has_age_extension() {{ echo "f"; }}
_db_has_age_preload() {{ echo "f"; }}
_container_postgres_mounts_match_config() {{ return 0; }}
_mark_age_free() {{ :; }}
_clear_age_free_marker() {{ :; }}
_compose() {{
    case "$*" in
        "up -d --wait"*) return 0 ;;
        "config --format json") printf '%s\\n' '{rollback_apply0_cfg}'; return 0 ;;
        "--profile redis config --format json") printf '%s\\n' '{empty_vol_cfg}'; return 0 ;;
        "--profile redis ps -a --services") return 0 ;;
    esac
    return 0
}}
cmd_start
echo "APPLY0_STAMP=$( [ -f "{rb_stamp}" ] && echo present || echo absent )"
'''
    r3 = subprocess.run(["bash", "-c", s3], capture_output=True, text=True, timeout=30)
    assert r3.returncode == 0, r3.stderr
    assert "APPLY0_STAMP=absent" in r3.stdout


def test_db_reconciled_marker_governs_cross_dir_update_detach_and_cmd_start_guard(tmp_path):
    """Round-37 Claude [P2] #1 + #2 + [P3] #2:
    1. When PostgreSQL core.runtime_state has session_primary_mode='postgres_reconciled'
       (e.g. fresh schema.sql bootstrap via `docker compose --profile redis up -d`,
       manual migration, or moved UNITARES_STATE_DIR with NO host stamp file),
       `_migrate_legacy_redis_state` skips keep_attached reconciliation cleanly
       AND auto-selects `--prefer-postgres` when detaching Redis.
    2. On a pre-existing stack starting with Redis opted in + APPLY=1, `cmd_start()`
       refuses BEFORE launching governance-mcp when PostgreSQL reports 'absent',
       and succeeds when PostgreSQL reports 'postgres_reconciled'.
    3. Pre-start rollback reverts `reconciled_marker_written=true` even when 0
       table rows were copied, and `overwritten_conflicts`/`pruned_pg_only_shadow`
       do NOT block pre-start rollback before `compose up` starts writers."""
    repo = tmp_path / "repo"
    (repo / "scripts" / "migration").mkdir(parents=True)
    (repo / "scripts" / "migration" / "migrate_redis_to_postgres.py").write_text("# stub\n")
    (repo / ".env").write_text("POSTGRES_DB=governance\nCOMPOSE_PROJECT_NAME=unitares_db_marker\n")

    attached_pg_cfg = json.dumps(
        {
            "services": {
                "governance-mcp": {
                    "environment": {
                        "REDIS_URL": "redis://redis:6379/0",
                        "REDIS_ENABLED": "",
                        "UNITARES_SESSION_MIRROR_APPLY": "",
                    }
                }
            }
        },
        separators=(",", ":"),
    )
    empty_vol_cfg = json.dumps(
        {"name": "unitares_db_marker", "services": {"redis": {}}, "volumes": {}},
        separators=(",", ":"),
    )
    cmd_start_sed = f"/^cmd_start()/,/^}}/p;{_REDIS_HELPER_SED}"

    # 1. Moved/empty UNITARES_STATE_DIR (ZERO host stamps!) + PG marker 'postgres_reconciled':
    #    a) keep_attached update skips migration cleanly;
    #    b) detaching Redis auto-selects --prefer-postgres!
    state_moved = tmp_path / "state_moved_empty"
    log_keep = tmp_path / "keep.log"
    log_detach = tmp_path / "detach.log"
    s1 = f'''
export UNITARES_STATE_DIR="{state_moved}"
unset REDIS_URL REDIS_ENABLED REDIS_SENTINEL_HOSTS UNITARES_PREFER_REDIS_MIGRATION UNITARES_PREFER_POSTGRES_MIGRATION
eval "$(sed -n '{_REDIS_HELPER_SED}' "{CLI}")"
_repo_root() {{ echo "{repo}"; }}

# 1a. Keep Redis attached with NO host stamp, PG has postgres_reconciled -> skips migration!
_compose() {{
    printf '%s\\n' "$*" >> "{log_keep}"
    case "$*" in
        "config --format json") printf '%s\\n' '{attached_pg_cfg}'; return 0 ;;
        "exec -T postgres-age psql "*"core.runtime_state"*) printf 'postgres_reconciled\\n'; return 0 ;;
        "--profile redis config --format json") printf '%s\\n' '{empty_vol_cfg}'; return 0 ;;
    esac
    return 0
}}
_migrate_legacy_redis_state
echo "KEEP_NO_STAMP_PENDING=$LEGACY_REDIS_PENDING_CUTOVER"

# 1b. Detach Redis with NO host stamp (fresh empty state_dir), PG has postgres_reconciled -> --prefer-postgres!
rm -rf "{state_moved}"
_compose() {{
    printf '%s\\n' "$*" >> "{log_detach}"
    case "$*" in
        "config --format json") printf '%s\\n' '{_DEFAULT_MCP_ENV_CFG}'; return 0 ;;
        "exec -T postgres-age psql "*"core.runtime_state"*) printf 'postgres_reconciled\\n'; return 0 ;;
        "--profile redis config --format json") printf '%s\\n' '{empty_vol_cfg}'; return 0 ;;
        "--profile redis ps -a --services") printf 'redis\\n'; return 0 ;;
        "--profile redis ps --status running --services") printf 'redis\\n'; return 0 ;;
        "build governance-mcp") return 0 ;;
        run*migrate_redis_to_postgres.py*)
            printf '{{"total_scanned":1,"total_migrated":0,"reconciled_marker_written":false,"processed_redis_keys":["session:s1"],"written_pg_keys":{{"oauth_state":[],"session_bindings":[],"onboard_pins":[],"identity_anchors":[],"provider_cooldowns":[]}}}}\\n'
            return 0 ;;
    esac
    return 0
}}
_migrate_legacy_redis_state
echo "DETACH_NO_STAMP_PENDING=$LEGACY_REDIS_PENDING_CUTOVER"
'''
    r1 = subprocess.run(["bash", "-c", s1], capture_output=True, text=True, timeout=30)
    assert r1.returncode == 0, r1.stderr
    assert "KEEP_NO_STAMP_PENDING=0" in r1.stdout
    assert "DETACH_NO_STAMP_PENDING=1" in r1.stdout
    assert "migrate_redis_to_postgres.py" not in log_keep.read_text(encoding="utf-8")
    detach_p1 = [
        line for line in log_detach.read_text(encoding="utf-8").splitlines()
        if "migrate_redis_to_postgres.py" in line
    ]
    assert len(detach_p1) == 1 and "--prefer-postgres" in detach_p1[0]

    # 2. Pre-existing stack cmd_start with Redis opted in + APPLY=1:
    #    refuses BEFORE launching governance-mcp when PG reports 'absent', succeeds when 'postgres_reconciled'!
    state_start = tmp_path / "state_cmd_start_guard"
    log_refused = tmp_path / "start_refused.log"
    log_allowed = tmp_path / "start_allowed.log"
    s2 = f'''
export UNITARES_STATE_DIR="{state_start}"
unset REDIS_URL REDIS_ENABLED REDIS_SENTINEL_HOSTS
eval "$(sed -n '{cmd_start_sed}' "{CLI}")"
_repo_root() {{ echo "{repo}"; }}
_has_homebrew_option() {{ return 1; }}
_is_homebrew_package() {{ return 1; }}
_require_compose_install() {{ return 0; }}
_guard_postgres_age_before_up() {{ return 0; }}
_db_has_age_extension() {{ echo "f"; }}
_db_has_age_preload() {{ echo "f"; }}
_container_postgres_mounts_match_config() {{ return 0; }}
_mark_age_free() {{ :; }}
_clear_age_free_marker() {{ :; }}

PG_MARKER="absent"
CUR_LOG="{log_refused}"
_compose() {{
    printf '%s\\n' "$*" >> "$CUR_LOG"
    case "$*" in
        "config --format json") printf '%s\\n' '{attached_pg_cfg}'; return 0 ;;
        "--profile redis config --format json") printf '%s\\n' '{empty_vol_cfg}'; return 0 ;;
        "--profile redis ps -a --services") printf 'governance-mcp\\nredis\\n'; return 0 ;;
        "up -d --wait postgres-age") return 0 ;;
        "--profile redis up -d --wait"*|"up -d --wait"*) return 0 ;;
        "exec -T postgres-age psql "*"core.runtime_state"*) printf '%s\\n' "$PG_MARKER"; return 0 ;;
    esac
    return 0
}}
cmd_start
echo "REFUSED_RC=$?"

PG_MARKER="postgres_reconciled"
CUR_LOG="{log_allowed}"
cmd_start
echo "ALLOWED_RC=$?"
'''
    r2 = subprocess.run(["bash", "-c", s2], capture_output=True, text=True, timeout=30)
    assert r2.returncode == 0, r2.stderr
    assert "REFUSED_RC=1" in r2.stdout
    assert "ALLOWED_RC=0" in r2.stdout
    assert "not been reconciled from Redis" in r2.stderr
    refused_calls = log_refused.read_text(encoding="utf-8").splitlines()
    assert "up -d --wait postgres-age" in refused_calls
    assert "--profile redis up -d --wait" not in refused_calls
    assert "up -d --wait" not in refused_calls
    assert "--profile redis up -d --wait" in log_allowed.read_text(encoding="utf-8").splitlines()

    # 3. Pre-start rollback with reconciled_marker_written=true + overwritten_conflicts>0:
    #    LEGACY_REDIS_ROLLBACK_BLOCKED stays 0 before compose up AND _revert_legacy_redis_migration
    #    invokes --revert-pg-keys-file - even when 0 table keys were written!
    state_rev = tmp_path / "state_marker_revert"
    log_rev = tmp_path / "marker_revert.log"
    s3 = f'''
export UNITARES_STATE_DIR="{state_rev}"
export UNITARES_PREFER_REDIS_MIGRATION=1
unset REDIS_URL REDIS_ENABLED REDIS_SENTINEL_HOSTS UNITARES_PREFER_POSTGRES_MIGRATION
eval "$(sed -n '{_REDIS_HELPER_SED}' "{CLI}")"
_repo_root() {{ echo "{repo}"; }}
_compose() {{
    printf '%s\\n' "$*" >> "{log_rev}"
    case "$*" in
        "config --format json") printf '%s\\n' '{attached_pg_cfg}'; return 0 ;;
        "exec -T postgres-age psql "*"core.runtime_state"*) printf 'absent\\n'; return 0 ;;
        "--profile redis ps -a --services") printf 'redis\\n'; return 0 ;;
        "--profile redis ps --status running --services") printf 'redis\\n'; return 0 ;;
        "build governance-mcp") return 0 ;;
        *--revert-pg-keys-file*) cat >/dev/null; echo "reverted marker"; return 0 ;;
        run*migrate_redis_to_postgres.py*)
            printf '{{"total_scanned":1,"total_migrated":0,"total_overwritten_conflicts":1,"total_pruned_pg_only_shadow":1,"reconciled_marker_written":true,"processed_redis_keys":["session:s1"],"written_pg_keys":{{"oauth_state":[],"session_bindings":[],"onboard_pins":[],"identity_anchors":[],"provider_cooldowns":[]}}}}\\n'
            return 0 ;;
    esac
    return 0
}}
_migrate_legacy_redis_state
echo "PRE_START_BLOCKED=$LEGACY_REDIS_ROLLBACK_BLOCKED"
_revert_legacy_redis_migration
echo "REVERT_RC=$?"
'''
    r3 = subprocess.run(["bash", "-c", s3], capture_output=True, text=True, timeout=30)
    assert r3.returncode == 0, r3.stderr
    assert "PRE_START_BLOCKED=0" in r3.stdout
    assert "REVERT_RC=0" in r3.stdout
    assert "--revert-pg-keys-file -" in log_rev.read_text(encoding="utf-8")


def test_cmd_start_gates_unretired_legacy_redis_when_detached_and_allows_retired_stamp(tmp_path):
    """Round-38 Claude [P2]: on a pre-existing Compose stack with NO REDIS_URL
    in .env (default detached optional Redis) and APPLY=1:
    1. If an unretired legacy `redis` container or `redis-data` volume exists,
       `cmd_start()` MUST refuse BEFORE running `compose up` / starting
       `governance-mcp` so live sessions/OAuth tokens are not stranded.
    2. Once retired (`redis` stopped + matching `redis-retired-<project>.stamp`),
       `cmd_start()` succeeds cleanly without friction."""
    repo = tmp_path / "repo"
    repo.mkdir()
    state_dir = tmp_path / "state_detached_gate"
    (repo / ".env").write_text("POSTGRES_DB=governance\nCOMPOSE_PROJECT_NAME=unitares_det_gate\n")
    vol_cfg = json.dumps(
        {
            "name": "unitares_det_gate",
            "services": {
                "redis": {
                    "volumes": [{"type": "volume", "source": "redis-data", "target": "/data"}]
                }
            },
            "volumes": {"redis-data": {"name": "unitares_det_gate_redis-data"}},
        },
        separators=(",", ":"),
    )
    cmd_start_sed = f"/^cmd_start()/,/^}}/p;{_REDIS_HELPER_SED}"
    log_refused = tmp_path / "det_refused.log"
    log_allowed = tmp_path / "det_allowed.log"

    script = f'''
export UNITARES_STATE_DIR="{state_dir}"
unset REDIS_URL REDIS_ENABLED REDIS_SENTINEL_HOSTS
eval "$(sed -n '{cmd_start_sed}' "{CLI}")"
_repo_root() {{ echo "{repo}"; }}
_has_homebrew_option() {{ return 1; }}
_is_homebrew_package() {{ return 1; }}
_require_compose_install() {{ return 0; }}
_guard_postgres_age_before_up() {{ return 0; }}
_db_has_age_extension() {{ echo "f"; }}
_db_has_age_preload() {{ echo "f"; }}
_container_postgres_mounts_match_config() {{ return 0; }}
_mark_age_free() {{ :; }}
_clear_age_free_marker() {{ :; }}
docker() {{
    if [ "$1" = "volume" ] && [ "$2" = "inspect" ] && [ "$3" = "unitares_det_gate_redis-data" ]; then
        printf '[{{"Name":"unitares_det_gate_redis-data","CreatedAt":"2026-12-28T05:00:00Z"}}]\\n'
        return 0
    fi
    return 1
}}

# 1. Pre-cutover Compose stack: detached Redis + legacy redis container/volume, NO retired stamp -> REFUSES!
CUR_LOG="{log_refused}"
REDIS_RUNNING=1
_compose() {{
    printf '%s\\n' "$*" >> "$CUR_LOG"
    case "$*" in
        "config --format json") printf '%s\\n' '{_DEFAULT_MCP_ENV_CFG}'; return 0 ;;
        "--profile redis config --format json") printf '%s\\n' '{vol_cfg}'; return 0 ;;
        "--profile redis ps -a --services") printf 'governance-mcp\\nredis\\n'; return 0 ;;
        "--profile redis ps --status running --services")
            if [ "$REDIS_RUNNING" = "1" ]; then printf 'redis\\n'; fi
            return 0 ;;
        "up -d --wait"*) return 0 ;;
    esac
    return 0
}}
cmd_start
echo "UNRETIRED_RC=$?"

# 2. Retired stack: stopped redis + matching redis-retired-<project>.stamp -> SUCCEEDS!
mkdir -p "{state_dir}"
printf 'vol|unitares_det_gate_redis-data|2026-12-28T05:00:00Z\\n' > "{state_dir}/redis-retired-unitares_det_gate.stamp"
REDIS_RUNNING=0
CUR_LOG="{log_allowed}"
cmd_start
echo "RETIRED_RC=$?"
'''
    out = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    assert "UNRETIRED_RC=1" in out.stdout
    assert "RETIRED_RC=0" in out.stdout
    assert "unretired legacy Redis container or storage detected" in out.stderr
    assert "up -d --wait" not in log_refused.read_text(encoding="utf-8")
    assert "up -d --wait" in log_allowed.read_text(encoding="utf-8")


def test_cmd_start_fails_closed_on_compose_config_inspection_errors(tmp_path):
    """Round-39 Codex [P1]: when `_redis_is_opted_in` or
    `_session_mirror_apply_disabled` returns rc > 1 (e.g. exit 2 on
    `docker compose config --format json` failure), `cmd_start()` MUST fail
    closed with non-zero exit BEFORE invoking `_compose up`."""
    repo = tmp_path / "repo"
    repo.mkdir()
    state_dir = tmp_path / "state_cfg_err"
    (repo / ".env").write_text("POSTGRES_DB=governance\nCOMPOSE_PROJECT_NAME=unitares_cfg_err\n")
    cmd_start_sed = f"/^cmd_start()/,/^}}/p;{_REDIS_HELPER_SED}"
    log_redis_err = tmp_path / "redis_rc2.log"
    log_apply_err = tmp_path / "apply_rc2.log"

    script = f'''
export UNITARES_STATE_DIR="{state_dir}"
unset REDIS_URL REDIS_ENABLED REDIS_SENTINEL_HOSTS
eval "$(sed -n '{cmd_start_sed}' "{CLI}")"
_repo_root() {{ echo "{repo}"; }}
_has_homebrew_option() {{ return 1; }}
_is_homebrew_package() {{ return 1; }}
_require_compose_install() {{ return 0; }}
_guard_postgres_age_before_up() {{ return 0; }}
_redis_storage_fingerprint() {{ echo ""; return 0; }}

# Case 1: _redis_is_opted_in returns 2 (compose config --format json fails) -> refuses!
CUR_LOG="{log_redis_err}"
_compose() {{
    printf '%s\\n' "$*" >> "$CUR_LOG"
    case "$*" in
        "config --format json") return 1 ;;
        "--profile redis ps -a --services") printf 'governance-mcp\\n'; return 0 ;;
    esac
    return 0
}}
cmd_start
echo "REDIS_OPT_ERR_RC=$?"

# Case 2: _redis_is_opted_in returns 1, _session_mirror_apply_disabled returns 2 -> refuses!
CUR_LOG="{log_apply_err}"
_redis_is_opted_in() {{ return 1; }}
_session_mirror_apply_disabled() {{ return 2; }}
_compose() {{
    printf '%s\\n' "$*" >> "$CUR_LOG"
    case "$*" in
        "--profile redis ps -a --services") printf 'governance-mcp\\n'; return 0 ;;
    esac
    return 0
}}
cmd_start
echo "APPLY_DIS_ERR_RC=$?"
'''
    out = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    assert "REDIS_OPT_ERR_RC=1" in out.stdout
    assert "APPLY_DIS_ERR_RC=1" in out.stdout
    assert "could not determine effective governance-mcp Redis/session settings" in out.stderr
    assert "up -d --wait" not in log_redis_err.read_text(encoding="utf-8")
    assert "up -d --wait" not in log_apply_err.read_text(encoding="utf-8")


def test_migrate_quiesced_runs_migrations_before_image_swap_and_blocks_while_age_installed(tmp_path):
    """On an already-running postgres-age container, _migrate_quiesced runs
    backup + migrations BEFORE swapping the image, then fails closed if 'age'
    is still in pg_extension so migration 089 runs with age.so present and
    pg_dump is not broken by a premature swap."""
    events = tmp_path / "events.log"
    script = f'''
export UNITARES_STATE_DIR="{tmp_path}/state"
eval "$(sed -n '/^_env_value()/,/^}}/p;/^_db_schema_version()/,/^}}/p;/^_wait_for_postgres()/,/^}}/p;/^_compose_postgres_meta()/,/^}}/p;/^_compose_has_age_preload()/,/^}}/p;/^_compose_project_name()/,/^}}/p;/^_compose_postgres_volumes()/,/^}}/p;/^_postgres_volume_fingerprint()/,/^}}/p;/^_age_free_marker_path()/,/^}}/p;/^_is_age_free_marked()/,/^}}/p;/^_mark_age_free()/,/^}}/p;/^_clear_age_free_marker()/,/^}}/p;/^_container_postgres_mounts_match_config()/,/^}}/p;/^_verify_existing_container_mounts_for_swap()/,/^}}/p;/^_db_has_age_extension()/,/^}}/p;/^_db_has_age_preload()/,/^}}/p;/^_backup_hint()/,/^}}/p;/^_migrate_quiesced()/,/^}}/p;/^_dialectic_frontier_advanced()/,/^}}/p;/^_recover_same_target_migration_failure()/,/^}}/p;/^_rollback_code()/,/^}}/p' "{CLI}")"
_container_postgres_mounts_match_config() {{ return 0; }}
_repo_root() {{ echo "{tmp_path}"; }}
_migration_db_url() {{ echo "postgresql://postgres:postgres@localhost:5432/governance"; }}
_compose() {{
    printf 'compose %s\\n' "$*" >> "{events}"
    case "$*" in
        "ps --status running --services")
            printf 'postgres-age\\n'
            return 0
            ;;
        "ps -a --services")
            printf 'postgres-age\\n'
            return 0
            ;;
        *"SELECT COALESCE(MAX(version), 0)"*)
            if [ -f "{tmp_path}/applied" ]; then echo 89; else echo 88; fi
            return 0
            ;;
        *"FROM pg_database WHERE datname"*)
            printf '{{"name":"governance","allow":true}}\\n'
            return 0
            ;;
        *"pg_extension WHERE extname = 'age'"*)
            echo t
            return 0
            ;;
        *"pg_db_role_setting"*)
            echo f
            return 0
            ;;
    esac
    return 0
}}
_backup_db() {{ printf 'backup %s\\n' "$1" >> "{events}"; BACKUP_FILE=/tmp/fake.sql.gz; return 0; }}
_migrations() {{
    printf 'migrations %s\\n' "$*" >> "{events}"
    if [ "$#" -eq 0 ]; then
        echo "1 pending migration (089)"
    else
        touch "{tmp_path}/applied"
    fi
    return 0
}}
_migrate_quiesced v5.3.0
rc=$?
printf 'rc=%d blocked=%s\\n' "$rc" "${{MIGRATION_AGE_SWAP_BLOCKED:-0}}" >> "{events}"
_recover_same_target_migration_failure v5.3.0
exit "$rc"
'''
    out = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=30)
    assert out.returncode == 1
    assert "Apache AGE is still installed in pg_extension" in out.stderr
    assert "Migrations 086 (SUPERSEDES) and 089 (RELATED_TO, RESPONDS_TO)" in out.stderr
    assert "without backfilling AGE Concept/ABOUT/RELATES_TO" in out.stderr
    assert "Verify knowledge.discovery_edges and confirm your pre-drop backup" in out.stderr
    assert "DROP EXTENSION IF EXISTS age CASCADE;" in out.stderr
    assert "RESET session_preload_libraries" in out.stderr
    assert "SET session_preload_libraries" in out.stderr
    assert "ALTER SYSTEM RESET session_preload_libraries; ALTER SYSTEM RESET shared_preload_libraries; SELECT pg_reload_conf();" in out.stderr
    assert "Leaving postgres-age running on its current image" in out.stderr
    trace = events.read_text().splitlines()
    # Backup and --apply ran on the existing container; no image swap happened.
    assert "backup v5.3.0" in trace
    assert "migrations --apply --dialectic-writers-quiesced" in trace
    assert not any("up -d --build --wait postgres-age" in line for line in trace)
    assert not any("up -d --no-build --wait" in line for line in trace)
    assert "rc=1 blocked=1" in trace


def test_migrate_quiesced_swaps_running_postgres_after_age_is_dropped(tmp_path):
    """Once 'age' is absent from pg_extension on an already-running
    postgres-age container, _migrate_quiesced runs migrations first and then
    updates postgres-age to the new image."""
    events = tmp_path / "events.log"
    proj = tmp_path.name.lower()
    vol_name = f"{proj}_postgres-age-data"
    cfg_json = json.dumps({
        "name": proj,
        "services": {
            "postgres-age": {
                "volumes": [
                    {"type": "volume", "source": "postgres-age-data", "target": "/var/lib/postgresql"}
                ]
            }
        },
        "volumes": {"postgres-age-data": {"name": vol_name}},
    })
    mounts_json = json.dumps({
        "Mounts": [{"Type": "volume", "Name": vol_name, "Destination": "/var/lib/postgresql"}],
        "Config": {"Env": ["PGDATA=/var/lib/postgresql/18/docker"]},
    })
    script = f'''
export UNITARES_STATE_DIR="{tmp_path}/state"
eval "$(sed -n '/^_env_value()/,/^}}/p;/^_db_schema_version()/,/^}}/p;/^_wait_for_postgres()/,/^}}/p;/^_compose_postgres_meta()/,/^}}/p;/^_compose_has_age_preload()/,/^}}/p;/^_compose_project_name()/,/^}}/p;/^_compose_postgres_volumes()/,/^}}/p;/^_postgres_volume_fingerprint()/,/^}}/p;/^_age_free_marker_path()/,/^}}/p;/^_is_age_free_marked()/,/^}}/p;/^_mark_age_free()/,/^}}/p;/^_clear_age_free_marker()/,/^}}/p;/^_has_existing_postgres_volume()/,/^}}/p;/^_container_postgres_mounts_match_config()/,/^}}/p;/^_verify_existing_container_mounts_for_swap()/,/^}}/p;/^_db_has_age_extension()/,/^}}/p;/^_db_has_age_preload()/,/^}}/p;/^_migrate_quiesced()/,/^}}/p' "{CLI}")"
_repo_root() {{ echo "{tmp_path}"; }}
_migration_db_url() {{ echo "postgresql://postgres:postgres@localhost:5432/governance"; }}
docker() {{
    case "$*" in
        "volume inspect"*) printf '%s|2026-12-28T00:00:00Z\\n' "{vol_name}"; return 0 ;;
        "inspect --format"*Mounts*) printf '%s\\n' '{mounts_json}'; return 0 ;;
    esac
    return 0
}}
_compose() {{
    printf 'compose %s\\n' "$*" >> "{events}"
    case "$*" in
        "config --format json")
            printf '%s\\n' '{cfg_json}'
            return 0
            ;;
        "ps --status running --services")
            printf 'postgres-age\\n'
            return 0
            ;;
        "ps -a --services")
            printf 'postgres-age\\n'
            return 0
            ;;
        "ps -a -q postgres-age")
            printf 'cid-pg\\n'
            return 0
            ;;
        *"SELECT COALESCE(MAX(version), 0)"*)
            echo 89
            return 0
            ;;
        *"FROM pg_database WHERE datname"*)
            printf '{{"name":"governance","allow":true}}\\n'
            return 0
            ;;
        *"pg_extension WHERE extname = 'age'"*)
            echo f
            return 0
            ;;
        *"pg_db_role_setting"*)
            echo f
            return 0
            ;;
    esac
    return 0
}}
_backup_db() {{ printf 'backup %s\\n' "$1" >> "{events}"; return 0; }}
_migrations() {{
    printf 'migrations %s\\n' "$*" >> "{events}"
    echo "No pending migrations"
    return 0
}}
_migrate_quiesced v5.3.0
'''
    out = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    trace = events.read_text().splitlines()
    idx_mig = next(i for i, line in enumerate(trace) if line.startswith("migrations"))
    idx_age = next(i for i, line in enumerate(trace) if "pg_extension WHERE extname = 'age'" in line)
    idx_up = next(i for i, line in enumerate(trace) if "compose up -d --build --wait postgres-age" in line)
    assert idx_mig < idx_age < idx_up


@pytest.mark.parametrize("age_present", ["t", "f"])
def test_migrate_quiesced_starts_stopped_preexisting_postgres_in_place(tmp_path, age_present):
    """A stopped pre-existing postgres-age container must be started with
    `compose start` (NOT `compose up --build`), migrated and AGE-checked first,
    blocked if 'age' is still in pg_extension, and swapped only after 'age' is absent."""
    events = tmp_path / "events.log"
    proj = tmp_path.name.lower()
    vol_name = f"{proj}_postgres-age-data"
    cfg_json = json.dumps({
        "name": proj,
        "services": {
            "postgres-age": {
                "volumes": [
                    {"type": "volume", "source": "postgres-age-data", "target": "/var/lib/postgresql"}
                ]
            }
        },
        "volumes": {"postgres-age-data": {"name": vol_name}},
    })
    mounts_json = json.dumps({
        "Mounts": [{"Type": "volume", "Name": vol_name, "Destination": "/var/lib/postgresql"}],
        "Config": {"Env": ["PGDATA=/var/lib/postgresql/18/docker"]},
    })
    script = f'''
export UNITARES_STATE_DIR="{tmp_path}/state"
eval "$(sed -n '/^_env_value()/,/^}}/p;/^_db_schema_version()/,/^}}/p;/^_wait_for_postgres()/,/^}}/p;/^_compose_postgres_meta()/,/^}}/p;/^_compose_has_age_preload()/,/^}}/p;/^_compose_project_name()/,/^}}/p;/^_compose_postgres_volumes()/,/^}}/p;/^_postgres_volume_fingerprint()/,/^}}/p;/^_age_free_marker_path()/,/^}}/p;/^_is_age_free_marked()/,/^}}/p;/^_mark_age_free()/,/^}}/p;/^_clear_age_free_marker()/,/^}}/p;/^_has_existing_postgres_volume()/,/^}}/p;/^_container_postgres_mounts_match_config()/,/^}}/p;/^_verify_existing_container_mounts_for_swap()/,/^}}/p;/^_db_has_age_extension()/,/^}}/p;/^_db_has_age_preload()/,/^}}/p;/^_migrate_quiesced()/,/^}}/p' "{CLI}")"
_repo_root() {{ echo "{tmp_path}"; }}
_migration_db_url() {{ echo "postgresql://postgres:postgres@localhost:5432/governance"; }}
docker() {{
    case "$*" in
        "volume inspect"*) printf '%s|2026-12-28T00:00:00Z\\n' "{vol_name}"; return 0 ;;
        "inspect --format"*Mounts*) printf '%s\\n' '{mounts_json}'; return 0 ;;
    esac
    return 0
}}
_compose() {{
    printf 'compose %s\\n' "$*" >> "{events}"
    case "$*" in
        "config --format json")
            printf '%s\\n' '{cfg_json}'
            return 0
            ;;
        "ps --status running --services")
            return 0
            ;;
        "ps -a --services")
            printf 'postgres-age\\ngovernance-mcp\\n'
            return 0
            ;;
        "ps -a -q postgres-age")
            printf 'cid-pg\\n'
            return 0
            ;;
        *"pg_isready"*)
            return 0
            ;;
        *"SELECT COALESCE(MAX(version), 0)"*)
            echo 89
            return 0
            ;;
        *"FROM pg_database WHERE datname"*)
            printf '{{"name":"governance","allow":true}}\\n'
            return 0
            ;;
        *"pg_extension WHERE extname = 'age'"*)
            echo {age_present}
            return 0
            ;;
        *"pg_db_role_setting"*)
            echo f
            return 0
            ;;
    esac
    return 0
}}
_backup_db() {{ printf 'backup %s\\n' "$1" >> "{events}"; BACKUP_FILE=/tmp/fake.sql.gz; return 0; }}
_migrations() {{
    printf 'migrations %s\\n' "$*" >> "{events}"
    if [ "$#" -eq 0 ]; then
        echo "1 pending migration (089)"
    fi
    return 0
}}
_migrate_quiesced v5.3.0
'''
    out = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=30)
    trace = events.read_text().splitlines()
    idx_start = next(i for i, line in enumerate(trace) if line == "compose start postgres-age")
    idx_ready = next(i for i, line in enumerate(trace) if "pg_isready" in line)
    idx_backup = next(i for i, line in enumerate(trace) if line == "backup v5.3.0")
    idx_apply = next(i for i, line in enumerate(trace) if line == "migrations --apply --dialectic-writers-quiesced")
    idx_age = next(i for i, line in enumerate(trace) if "pg_extension WHERE extname = 'age'" in line)
    assert idx_start < idx_ready < idx_backup < idx_apply < idx_age
    if age_present == "t":
        assert out.returncode == 1
        assert "Apache AGE is still installed in pg_extension" in out.stderr
        assert not any("up -d --build --wait postgres-age" in line for line in trace)
    else:
        assert out.returncode == 0, out.stderr
        idx_up = next(i for i, line in enumerate(trace) if "compose up -d --build --wait postgres-age" in line)
        assert idx_age < idx_up


def test_migrate_quiesced_custom_pg_env_and_pre_drop_backup_when_no_pending_migrations(tmp_path):
    """When No pending migrations AND age is still installed, _migrate_quiesced
    must still take a pre-drop backup, interpolate custom hyphenated
    POSTGRES_USER/POSTGRES_DB with properly quoted SQL identifiers into
    instructions, and warn honestly if schema < 89."""
    (tmp_path / ".env").write_text("POSTGRES_USER=unitares-app\nPOSTGRES_DB=unitares-prod\n")
    events = tmp_path / "events.log"
    script = f'''
export UNITARES_STATE_DIR="{tmp_path}/state"
eval "$(sed -n '/^_env_value()/,/^}}/p;/^_db_schema_version()/,/^}}/p;/^_wait_for_postgres()/,/^}}/p;/^_compose_postgres_meta()/,/^}}/p;/^_compose_has_age_preload()/,/^}}/p;/^_compose_project_name()/,/^}}/p;/^_compose_postgres_volumes()/,/^}}/p;/^_postgres_volume_fingerprint()/,/^}}/p;/^_age_free_marker_path()/,/^}}/p;/^_is_age_free_marked()/,/^}}/p;/^_mark_age_free()/,/^}}/p;/^_clear_age_free_marker()/,/^}}/p;/^_has_existing_postgres_volume()/,/^}}/p;/^_guard_absent_postgres_volume()/,/^}}/p;/^_container_postgres_mounts_match_config()/,/^}}/p;/^_verify_existing_container_mounts_for_swap()/,/^}}/p;/^_db_has_age_extension()/,/^}}/p;/^_db_has_age_preload()/,/^}}/p;/^_migrate_quiesced()/,/^}}/p' "{CLI}")"
_container_postgres_mounts_match_config() {{ return 0; }}
_repo_root() {{ echo "{tmp_path}"; }}
_migration_db_url() {{ echo "postgresql://unitares-app:pw@localhost:5432/unitares-prod"; }}
_compose() {{
    printf 'compose %s\\n' "$*" >> "{events}"
    case "$*" in
        "ps --status running --services")
            printf 'postgres-age\\n'
            return 0
            ;;
        *"SELECT COALESCE(MAX(version), 0)"*)
            echo 88
            return 0
            ;;
        *"FROM pg_database WHERE datname"*)
            printf '{{"name":"unitares-prod","allow":true}}\\n'
            return 0
            ;;
        *"pg_extension WHERE extname = 'age'"*)
            echo t
            return 0
            ;;
        *"pg_db_role_setting"*)
            echo f
            return 0
            ;;
    esac
    return 0
}}
_backup_db() {{ printf 'backup %s\\n' "$1" >> "{events}"; BACKUP_FILE=/tmp/pre-drop.sql.gz; return 0; }}
_migrations() {{
    printf 'migrations %s\\n' "$*" >> "{events}"
    echo "No pending migrations"
    return 0
}}
unset POSTGRES_USER POSTGRES_DB
_migrate_quiesced v5.3.0
'''
    out = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=30)
    assert out.returncode == 1
    assert "backup v5.3.0" in events.read_text().splitlines()
    assert "WARNING: schema version is 88 (< 89)" in out.stderr
    assert "Migration 089 (schema" not in out.stderr
    assert 'psql -U unitares-app -d unitares-prod -c "DROP EXTENSION IF EXISTS age CASCADE;"' in out.stderr
    assert 'ALTER DATABASE \\"unitares-prod\\" RESET session_preload_libraries; ALTER ROLE \\"unitares-app\\" RESET session_preload_libraries; ALTER ROLE \\"unitares-app\\" IN DATABASE \\"unitares-prod\\" RESET session_preload_libraries;' in out.stderr
    assert "psql -U postgres -d governance" not in out.stderr


@pytest.mark.parametrize("volume_exists", [True, False])
def test_migrate_quiesced_blocks_existing_volume_when_container_absent_and_allows_fresh_install(
    tmp_path, volume_exists
):
    """After `docker compose down` removes containers while keeping the
    postgres-age-data volume, _migrate_quiesced must fail closed WITHOUT
    calling `compose up -d --build --wait postgres-age`; a fresh install
    (no container and no existing volume) still proceeds normally."""
    events = tmp_path / "events.log"
    proj = tmp_path.name.lower()
    vol_name = f"{proj}_postgres-age-data"
    cfg_json = json.dumps({
        "name": proj,
        "services": {
            "postgres-age": {
                "volumes": [
                    {"type": "volume", "source": "postgres-age-data", "target": "/var/lib/postgresql"}
                ]
            }
        },
        "volumes": {"postgres-age-data": {"name": vol_name}},
    })
    script = f'''
export UNITARES_STATE_DIR="{tmp_path}/state"
eval "$(sed -n '/^_env_value()/,/^}}/p;/^_db_schema_version()/,/^}}/p;/^_wait_for_postgres()/,/^}}/p;/^_compose_postgres_meta()/,/^}}/p;/^_compose_has_age_preload()/,/^}}/p;/^_compose_project_name()/,/^}}/p;/^_compose_postgres_volumes()/,/^}}/p;/^_postgres_volume_fingerprint()/,/^}}/p;/^_age_free_marker_path()/,/^}}/p;/^_is_age_free_marked()/,/^}}/p;/^_mark_age_free()/,/^}}/p;/^_clear_age_free_marker()/,/^}}/p;/^_has_existing_postgres_volume()/,/^}}/p;/^_guard_absent_postgres_volume()/,/^}}/p;/^_container_postgres_mounts_match_config()/,/^}}/p;/^_verify_existing_container_mounts_for_swap()/,/^}}/p;/^_db_has_age_extension()/,/^}}/p;/^_db_has_age_preload()/,/^}}/p;/^_backup_hint()/,/^}}/p;/^_migrate_quiesced()/,/^}}/p;/^_dialectic_frontier_advanced()/,/^}}/p;/^_recover_same_target_migration_failure()/,/^}}/p' "{CLI}")"
_repo_root() {{ echo "{tmp_path}"; }}
_migration_db_url() {{ echo "postgresql://postgres:postgres@localhost:5432/governance"; }}
docker() {{
    printf 'docker %s\\n' "$*" >> "{events}"
    case "$*" in
        "volume inspect"*)
            if [ "{1 if volume_exists else 0}" = "1" ]; then
                printf '%s|2026-12-28T00:00:00Z\\n' "{vol_name}"
                return 0
            fi
            echo "Error response from daemon: no such volume" >&2
            return 1
            ;;
    esac
    return 0
}}
_compose() {{
    printf 'compose %s\\n' "$*" >> "{events}"
    case "$*" in
        "config --format json")
            printf '%s\\n' '{cfg_json}'
            return 0
            ;;
        "ps --status running --services"|"ps -a --services")
            return 0
            ;;
        *"SELECT COALESCE(MAX(version), 0)"*)
            echo 89
            return 0
            ;;
        *"FROM pg_database WHERE datname"*)
            printf '{{"name":"governance","allow":true}}\\n'
            return 0
            ;;
        *"pg_extension WHERE extname = 'age'"*)
            echo f
            return 0
            ;;
        *"pg_db_role_setting"*)
            echo f
            return 0
            ;;
    esac
    return 0
}}
_backup_db() {{ printf 'backup %s\\n' "$1" >> "{events}"; return 0; }}
_migrations() {{
    printf 'migrations %s\\n' "$*" >> "{events}"
    echo "No pending migrations"
    return 0
}}
unset COMPOSE_PROJECT_NAME UNITARES_AGE_VOLUME_VERIFIED
_migrate_quiesced v5.3.0
rc=$?
printf 'rc=%d blocked=%s existed=%s\\n' "$rc" "${{MIGRATION_AGE_SWAP_BLOCKED:-0}}" "${{MIGRATION_PG_CONTAINER_EXISTED:-0}}" >> "{events}"
if [ "$rc" -ne 0 ]; then
    _recover_same_target_migration_failure v5.3.0
fi
exit "$rc"
'''
    out = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=30)
    trace = events.read_text().splitlines()
    if volume_exists:
        assert out.returncode == 1
        assert f"persistent postgres-age volume already exists ({vol_name})" in out.stderr
        assert "UNITARES_AGE_VOLUME_VERIFIED=1 unitares update --to v5.3.0" in out.stderr
        assert "Leaving the existing postgres-age-data volume untouched" in out.stderr
        assert "Leaving postgres-age running on its current image" not in out.stderr
        assert not any("up -d --build --wait postgres-age" in line for line in trace)
        assert "rc=1 blocked=1 existed=0" in trace
    else:
        assert out.returncode == 0, out.stderr
        assert any("compose up -d --build --wait postgres-age" in line for line in trace)
        assert "rc=0 blocked=0 existed=1" in trace


def test_migrate_quiesced_blocks_recovery_restart_when_age_probe_fails(tmp_path):
    """When _db_has_age_extension fails (non-zero psql exit), _migrate_quiesced
    must set MIGRATION_AGE_SWAP_BLOCKED=1 so same-target recovery never runs
    `compose up -d --no-build --wait postgres-age`."""
    events = tmp_path / "events.log"
    script = f'''
export UNITARES_STATE_DIR="{tmp_path}/state"
eval "$(sed -n '/^_env_value()/,/^}}/p;/^_db_schema_version()/,/^}}/p;/^_wait_for_postgres()/,/^}}/p;/^_compose_postgres_meta()/,/^}}/p;/^_compose_has_age_preload()/,/^}}/p;/^_compose_project_name()/,/^}}/p;/^_compose_postgres_volumes()/,/^}}/p;/^_postgres_volume_fingerprint()/,/^}}/p;/^_age_free_marker_path()/,/^}}/p;/^_is_age_free_marked()/,/^}}/p;/^_mark_age_free()/,/^}}/p;/^_clear_age_free_marker()/,/^}}/p;/^_has_existing_postgres_volume()/,/^}}/p;/^_guard_absent_postgres_volume()/,/^}}/p;/^_container_postgres_mounts_match_config()/,/^}}/p;/^_verify_existing_container_mounts_for_swap()/,/^}}/p;/^_db_has_age_extension()/,/^}}/p;/^_db_has_age_preload()/,/^}}/p;/^_backup_hint()/,/^}}/p;/^_migrate_quiesced()/,/^}}/p;/^_dialectic_frontier_advanced()/,/^}}/p;/^_recover_same_target_migration_failure()/,/^}}/p' "{CLI}")"
_container_postgres_mounts_match_config() {{ return 0; }}
_repo_root() {{ echo "{tmp_path}"; }}
_migration_db_url() {{ echo "postgresql://postgres:postgres@localhost:5432/governance"; }}
_compose() {{
    printf 'compose %s\\n' "$*" >> "{events}"
    case "$*" in
        "ps --status running --services")
            printf 'postgres-age\\n'
            return 0
            ;;
        "ps -a --services")
            printf 'postgres-age\\n'
            return 0
            ;;
        *"SELECT COALESCE(MAX(version), 0)"*)
            echo 89
            return 0
            ;;
        *"FROM pg_database WHERE datname"*)
            printf '{{"name":"governance","allow":true}}\\n'
            return 0
            ;;
        *"pg_extension WHERE extname = 'age'"*)
            return 2
            ;;
    esac
    return 0
}}
_migrations() {{ echo "No pending migrations"; return 0; }}
_migrate_quiesced v5.3.0
rc=$?
printf 'rc=%d blocked=%s\\n' "$rc" "${{MIGRATION_AGE_SWAP_BLOCKED:-0}}" >> "{events}"
_recover_same_target_migration_failure v5.3.0
exit "$rc"
'''
    out = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=30)
    assert out.returncode == 1
    assert "could not verify whether Apache AGE is still installed" in out.stderr
    assert "Leaving postgres-age on its current image" in out.stderr
    trace = events.read_text().splitlines()
    assert "rc=1 blocked=1" in trace
    assert not any("up -d --no-build --wait" in line for line in trace)
    assert not any("up -d --build --wait postgres-age" in line for line in trace)


@pytest.mark.parametrize("verified", [False, True])
def test_cmd_start_and_cmd_update_guard_existing_volume_after_compose_down(tmp_path, verified):
    """End-to-end check after `docker compose down` (no containers, existing
    postgres-age-data volume): both `unitares start` and `unitares update`
    (same-target AND cross-version preflight) must refuse before `compose up`
    unless UNITARES_AGE_VOLUME_VERIFIED=1 is set, and `unitares update` must
    reach the volume guard instead of telling the operator to run `unitares start`."""
    env, log = _fake_bin(tmp_path, launchd=False, compose=True, services="")
    repo, remote = _checkout_on_release(tmp_path)
    env["UNITARES_UPDATE_REMOTE"] = str(remote)
    # Create a v2.0.0 tag on remote so we can also exercise cross-version preflight.
    work = tmp_path / "work_v2_vol"
    subprocess.run(["git", "clone", "-q", str(remote), str(work)], check=True)
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-C", str(work)]
    subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", "v2.0.0"], check=True)
    subprocess.run([*git, "tag", "-a", "v2.0.0", "-m", "v2.0.0"], check=True)
    subprocess.run(["git", "-C", str(work), "push", "-q", "origin", "HEAD:refs/heads/master", "--tags"], check=True)

    # Teach fake docker stub to report an existing postgres-age-data volume and no containers.
    vol_name = f"{repo.name.lower()}_postgres-age-data"
    docker_bin = tmp_path / "bin" / "docker"
    docker_bin.write_text(
        docker_bin.read_text().replace(
            'case "$*" in "volume inspect"*)\n'
            '  echo "Error response from daemon: no such volume" >&2\n'
            '  exit 1\n'
            ';; esac\n',
            f'case "$*" in "volume inspect"*)\n'
            f'  printf \'%s|2026-12-28T00:00:00Z\\n\' "{vol_name}"\n'
            '  exit 0\n'
            ';; esac\n',
        ).replace(
            "\nexit 0\n",
            '\ncase "$*" in *"SELECT COALESCE(MAX(version), 0)"*) echo 89; exit 0 ;; '
            '*"FROM pg_database WHERE datname"*) printf \'{"name":"governance","allow":true}\\n\'; exit 0 ;; '
            '*"pg_extension WHERE extname = \'age\'"*) echo f; exit 0 ;; '
            '*"pg_db_role_setting"*) echo f; exit 0 ;; esac\nexit 0\n',
        )
    )
    docker_bin.chmod(0o755)
    (repo / "scripts" / "dev").mkdir(parents=True, exist_ok=True)
    (repo / "scripts" / "dev" / "apply_migrations.py").write_text("print('No pending migrations')\n")
    env["UNITARES_AGE_VOLUME_VERIFIED"] = "1" if verified else "0"

    server, stub_url = _start_stub({
        "/health/deep": (200, {"status": "healthy"}),
        "/health": (200, HEALTH_STUB),
    })
    env["UNITARES_URL"] = stub_url
    try:
        # 1) `unitares start`
        log.unlink(missing_ok=True)
        start_res = subprocess.run(
            [str(repo / "scripts" / "unitares"), "start"],
            env=env, capture_output=True, text=True, timeout=60,
        )
        start_calls = log.read_text() if log.exists() else ""
        if not verified:
            assert start_res.returncode == 1
            assert f"persistent postgres-age volume already exists ({vol_name})" in start_res.stderr
            assert "UNITARES_AGE_VOLUME_VERIFIED=1 unitares start" in start_res.stderr
            assert " up " not in start_calls
        else:
            assert start_res.returncode == 0, start_res.stderr
            assert "up -d --wait" in start_calls

        # 2) `unitares update --to v1.0.0 --yes` (same-target)
        log.unlink(missing_ok=True)
        same_res = subprocess.run(
            [str(repo / "scripts" / "unitares"), "update", "--to", "v1.0.0", "--yes"],
            env=env, capture_output=True, text=True, timeout=60,
        )
        same_calls = log.read_text() if log.exists() else ""
        assert "Start one with: unitares start" not in same_res.stderr
        if not verified:
            assert same_res.returncode == 1
            assert f"persistent postgres-age volume already exists ({vol_name})" in same_res.stderr
            assert "Leaving the existing postgres-age-data volume untouched" in same_res.stderr
            assert " up " not in same_calls
        else:
            # Proceeds past the volume guard into `compose up -d --build --wait postgres-age`.
            assert same_res.returncode == 0, same_res.stderr
            assert "up -d --build --wait postgres-age" in same_calls

        # 3) `unitares update --to v2.0.0 --yes` (cross-version preflight)
        if not verified:
            log.unlink(missing_ok=True)
            cross_res = subprocess.run(
                [str(repo / "scripts" / "unitares"), "update", "--to", "v2.0.0", "--yes"],
                env=env, capture_output=True, text=True, timeout=60,
            )
            cross_calls = log.read_text() if log.exists() else ""
            assert cross_res.returncode == 1
            assert "Start one with: unitares start" not in cross_res.stderr
            assert f"persistent postgres-age volume already exists ({vol_name})" in cross_res.stderr
            assert "git checkout <prior-tag>" in cross_res.stderr
            assert "unitares-postgres:v5.2.0" not in cross_res.stderr
            assert " up " not in cross_calls
    finally:
        server.shutdown()


@pytest.mark.parametrize(
    ("running", "extra_args"),
    [
        (True, []),
        (False, []),
        (True, ["--build"]),
        (False, ["--build"]),
    ],
)
def test_cmd_start_refuses_existing_age_container_before_compose_up(tmp_path, running, extra_args):
    """`unitares start` (including `--build`) must inspect any existing running
    or stopped postgres-age container before calling `compose up`, refusing
    fail-closed (and clearing any stale marker) whenever `age` is still in
    pg_extension — even if UNITARES_AGE_VOLUME_VERIFIED=1 is set."""
    env, log = _fake_bin(tmp_path, launchd=False, compose=True, services="postgres-age")
    repo, _ = _checkout_on_release(tmp_path)
    running_out = "postgres-age" if running else ""
    docker_bin = tmp_path / "bin" / "docker"
    docker_bin.write_text(
        docker_bin.read_text().replace(
            "\nexit 0\n",
            f'\ncase "$*" in *"ps --status running --services"*) '
            f'if [ -n "{running_out}" ]; then printf \'%s\\n\' "{running_out}"; fi; exit 0 ;; '
            '*"pg_isready"*) exit 0 ;; '
            '*"FROM pg_database WHERE datname"*) printf \'{"name":"governance","allow":true}\\n\'; exit 0 ;; '
            '*"pg_extension WHERE extname = \'age\'"*) echo t; exit 0 ;; '
            '*"pg_db_role_setting"*) echo f; exit 0 ;; esac\nexit 0\n',
        )
    )
    docker_bin.chmod(0o755)
    # Seed a stale no-AGE marker to prove live pg_extension='t' overrides and clears it.
    marker = tmp_path / "state" / "no-age-verified" / f"{repo.name.lower()}.stamp"
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text("verified\n")
    env["UNITARES_AGE_VOLUME_VERIFIED"] = "1"

    res = subprocess.run(
        [str(repo / "scripts" / "unitares"), "start", *extra_args],
        env=env, capture_output=True, text=True, timeout=60,
    )
    calls = log.read_text() if log.exists() else ""
    assert res.returncode == 1
    assert "Apache AGE is still installed in pg_extension on the existing postgres-age container" in res.stderr
    assert "Run 'unitares update' first" in res.stderr
    assert " up " not in calls
    if not running:
        assert "start postgres-age" in calls
    assert not marker.exists()


def test_cmd_start_writes_no_age_marker_and_allows_subsequent_compose_down_restart(tmp_path):
    """Once `unitares start` verifies `has_age = f` on an existing container, it
    writes a persistent no-AGE marker under UNITARES_STATE_DIR so a subsequent
    `docker compose down && unitares start` succeeds without requiring
    UNITARES_AGE_VOLUME_VERIFIED=1."""
    env, log = _fake_bin(tmp_path, launchd=False, compose=True, services="postgres-age")
    repo, _ = _checkout_on_release(tmp_path)
    vol_name = f"{repo.name.lower()}_postgres-age-data"
    container_state = tmp_path / "container_present"
    container_state.write_text("1")
    cfg_json = json.dumps({
        "name": repo.name.lower(),
        "services": {
            "governance-mcp": {"environment": {}},
            "postgres-age": {
                "volumes": [
                    {"type": "volume", "source": "postgres-age-data", "target": "/var/lib/postgresql"}
                ]
            }
        },
        "volumes": {"postgres-age-data": {"name": vol_name}},
    })

    mounts_json = json.dumps({
        "Mounts": [{"Type": "volume", "Name": vol_name, "Destination": "/var/lib/postgresql"}],
        "Config": {"Env": ["PGDATA=/var/lib/postgresql/18/docker"]},
    })
    docker_bin = tmp_path / "bin" / "docker"
    docker_bin.write_text(
        "#!/bin/sh\n"
        f"echo \"$*\" >> {log}\n"
        "[ \"$1 $2\" = \"compose version\" ] && exit 0\n"
        f'case "$*" in '
        f'*"config --format json"*) printf \'%s\\n\' \'{cfg_json}\'; exit 0 ;; '
        f'*"ps -a --services"*) if [ -f "{container_state}" ]; then printf \'postgres-age\\ngovernance-mcp\\n\'; fi; exit 0 ;; '
        f'*"ps --status running --services"*) if [ -f "{container_state}" ]; then printf \'postgres-age\\n\'; fi; exit 0 ;; '
        f'*"ps -a -q postgres-age"*) if [ -f "{container_state}" ]; then printf \'cid-pg\\n\'; fi; exit 0 ;; '
        f'"inspect --format"*Mounts*) printf \'%s\\n\' \'{mounts_json}\'; exit 0 ;; '
        f'"volume inspect"*) printf \'%s|2026-12-28T00:00:00Z\\n\' "{vol_name}"; exit 0 ;; '
        '*"FROM pg_database WHERE datname"*) printf \'{"name":"governance","allow":true}\\n\'; exit 0 ;; '
        '*"pg_extension WHERE extname = \'age\'"*) echo f; exit 0 ;; '
        '*"pg_db_role_setting"*) echo f; exit 0 ;; '
        "esac\nexit 0\n"
    )
    docker_bin.chmod(0o755)
    env.pop("UNITARES_AGE_VOLUME_VERIFIED", None)

    # 1) Existing container with has_age = f succeeds and writes the volume-bound marker.
    first = subprocess.run(
        [str(repo / "scripts" / "unitares"), "start"],
        env=env, capture_output=True, text=True, timeout=60,
    )
    assert first.returncode == 0, first.stderr
    assert "up -d --wait" in log.read_text()
    marker = tmp_path / "state" / "no-age-verified" / f"{repo.name.lower()}.stamp"
    assert marker.exists()
    assert marker.read_text().strip() == (
        "pgdata=/var/lib/postgresql/18/docker\n"
        f"{vol_name}|2026-12-28T00:00:00Z|/var/lib/postgresql"
    )

    # 2) Simulate `docker compose down` (container removed, volume remains):
    # subsequent `unitares start` succeeds WITHOUT UNITARES_AGE_VOLUME_VERIFIED=1.
    container_state.unlink()
    log.unlink(missing_ok=True)
    second = subprocess.run(
        [str(repo / "scripts" / "unitares"), "start"],
        env=env, capture_output=True, text=True, timeout=60,
    )
    assert second.returncode == 0, second.stderr
    assert "up -d --wait" in log.read_text()


def test_migrate_quiesced_default_blocks_recovery_when_backup_fails_before_age_probe(tmp_path):
    """On an unverified install with pg_preexisting=1, if _backup_db fails
    BEFORE _db_has_age_extension runs, MIGRATION_AGE_SWAP_BLOCKED defaults to 1
    so same-target recovery NEVER runs `compose up` on postgres-age, while
    cross-version _rollback_code (MIGRATION_AGE_EXTENSION_FOUND=0) still rolls
    back to the previous AGE-capable checkout cleanly."""
    events = tmp_path / "events.log"
    script = f'''
export UNITARES_STATE_DIR="{tmp_path}/state"
eval "$(sed -n '/^_env_value()/,/^}}/p;/^_db_schema_version()/,/^}}/p;/^_wait_for_postgres()/,/^}}/p;/^_compose_postgres_meta()/,/^}}/p;/^_compose_has_age_preload()/,/^}}/p;/^_compose_project_name()/,/^}}/p;/^_compose_postgres_volumes()/,/^}}/p;/^_postgres_volume_fingerprint()/,/^}}/p;/^_age_free_marker_path()/,/^}}/p;/^_is_age_free_marked()/,/^}}/p;/^_mark_age_free()/,/^}}/p;/^_clear_age_free_marker()/,/^}}/p;/^_container_postgres_mounts_match_config()/,/^}}/p;/^_verify_existing_container_mounts_for_swap()/,/^}}/p;/^_db_has_age_extension()/,/^}}/p;/^_db_has_age_preload()/,/^}}/p;/^_backup_hint()/,/^}}/p;/^_migrate_quiesced()/,/^}}/p;/^_dialectic_frontier_advanced()/,/^}}/p;/^_recover_same_target_migration_failure()/,/^}}/p;/^_rollback_code()/,/^}}/p' "{CLI}")"
_container_postgres_mounts_match_config() {{ return 0; }}
_repo_root() {{ echo "{tmp_path}"; }}
_migration_db_url() {{ echo "postgresql://postgres:postgres@localhost:5432/governance"; }}
git() {{ printf 'git %s\\n' "$*" >> "{events}"; return 0; }}
_compose() {{
    printf 'compose %s\\n' "$*" >> "{events}"
    case "$*" in
        "ps --status running --services"|"ps -a --services")
            printf 'postgres-age\\n'
            return 0
            ;;
        *"SELECT COALESCE(MAX(version), 0)"*)
            echo 88
            return 0
            ;;
    esac
    return 0
}}
_migrations() {{ echo "1 pending migration (089)"; return 0; }}
_backup_db() {{ printf 'backup-fail %s\\n' "$1" >> "{events}"; return 1; }}
_migrate_quiesced v5.3.0
rc=$?
printf 'rc=%d blocked=%s found=%s\\n' "$rc" "${{MIGRATION_AGE_SWAP_BLOCKED:-0}}" "${{MIGRATION_AGE_EXTENSION_FOUND:-0}}" >> "{events}"
printf -- '---same-target---\\n' >> "{events}"
_recover_same_target_migration_failure v5.3.0
printf -- '---rollback---\\n' >> "{events}"
_rollback_code "{tmp_path}" v5.2.0 abcdef v5.3.0
exit "$rc"
'''
    out = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=30)
    assert out.returncode == 1
    assert "Leaving postgres-age on its current image" in out.stderr
    assert "Rolling the code back to v5.2.0" in out.stderr
    assert "Clear Apache AGE as instructed above" not in out.stderr
    trace = events.read_text().splitlines()
    idx_same = trace.index("---same-target---")
    idx_roll = trace.index("---rollback---")
    same_slice = trace[idx_same:idx_roll]
    roll_slice = trace[idx_roll:]
    assert "backup-fail v5.3.0" in trace
    assert "rc=1 blocked=1 found=0" in trace
    assert "compose start postgres-age" in same_slice
    assert not any("compose up " in line for line in same_slice)
    assert any("git -C" in line and "checkout --quiet --detach abcdef" in line for line in roll_slice)
    assert any("compose up -d --build --wait" in line for line in roll_slice)


def test_migrate_quiesced_early_stop_failure_blocks_unverified_same_target_restart(tmp_path):
    """On an unverified install (no age-free marker), an early stop-writers
    failure keeps MIGRATION_AGE_SWAP_BLOCKED=1 so same-target recovery restores
    pre-existing containers via `compose start` and NEVER runs `compose up`."""
    events = tmp_path / "events.log"
    script = f'''
export UNITARES_STATE_DIR="{tmp_path}/state"
eval "$(sed -n '/^_env_value()/,/^}}/p;/^_db_schema_version()/,/^}}/p;/^_wait_for_postgres()/,/^}}/p;/^_compose_postgres_meta()/,/^}}/p;/^_compose_has_age_preload()/,/^}}/p;/^_compose_project_name()/,/^}}/p;/^_compose_postgres_volumes()/,/^}}/p;/^_postgres_volume_fingerprint()/,/^}}/p;/^_age_free_marker_path()/,/^}}/p;/^_is_age_free_marked()/,/^}}/p;/^_mark_age_free()/,/^}}/p;/^_clear_age_free_marker()/,/^}}/p;/^_container_postgres_mounts_match_config()/,/^}}/p;/^_verify_existing_container_mounts_for_swap()/,/^}}/p;/^_db_has_age_extension()/,/^}}/p;/^_db_has_age_preload()/,/^}}/p;/^_backup_hint()/,/^}}/p;/^_migrate_quiesced()/,/^}}/p;/^_dialectic_frontier_advanced()/,/^}}/p;/^_recover_same_target_migration_failure()/,/^}}/p' "{CLI}")"
_container_postgres_mounts_match_config() {{ return 0; }}
_repo_root() {{ echo "{tmp_path}"; }}
_compose() {{
    printf 'compose %s\\n' "$*" >> "{events}"
    case "$*" in
        "ps --status running --services"|"ps -a --services")
            printf 'postgres-age\\ngovernance-mcp\\n'
            return 0
            ;;
        "stop governance-mcp lease-plane")
            return 1
            ;;
    esac
    return 0
}}
_migrate_quiesced v5.3.0
rc=$?
printf 'rc=%d blocked=%s existed=%s\\n' "$rc" "${{MIGRATION_AGE_SWAP_BLOCKED:-0}}" "${{MIGRATION_PG_CONTAINER_EXISTED:-0}}" >> "{events}"
_recover_same_target_migration_failure v5.3.0
exit "$rc"
'''
    out = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=30)
    assert out.returncode == 1
    assert "could not confirm governance-mcp and lease-plane stopped" in out.stderr
    assert "Leaving postgres-age on its current image" in out.stderr
    trace = events.read_text().splitlines()
    assert "rc=1 blocked=1 existed=1" in trace
    assert "compose start postgres-age governance-mcp" in trace
    assert not any("compose up " in line for line in trace)


def test_migrate_quiesced_backup_failure_allows_same_target_recovery_when_age_free_marked(tmp_path):
    """On an already-verified no-AGE install (_is_age_free_marked true), a
    backup failure keeps MIGRATION_AGE_SWAP_BLOCKED=0 so normal same-target
    recovery restarts the previously running stack."""
    events = tmp_path / "events.log"
    proj = tmp_path.name.lower()
    vol_name = f"{proj}_postgres-age-data"
    cfg_json = json.dumps({
        "name": proj,
        "services": {
            "governance-mcp": {"environment": {}},
            "postgres-age": {
                "volumes": [
                    {"type": "volume", "source": "postgres-age-data", "target": "/var/lib/postgresql"}
                ]
            }
        },
        "volumes": {"postgres-age-data": {"name": vol_name}},
    })
    marker = tmp_path / "state" / "no-age-verified" / f"{proj}.stamp"
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(
        "pgdata=/var/lib/postgresql/18/docker\n"
        f"{vol_name}|2026-12-28T00:00:00Z|/var/lib/postgresql\n"
    )
    script = f'''
export UNITARES_STATE_DIR="{tmp_path}/state"
eval "$(sed -n '/^_env_value()/,/^}}/p;/^_db_schema_version()/,/^}}/p;/^_wait_for_postgres()/,/^}}/p;/^_compose_postgres_meta()/,/^}}/p;/^_compose_has_age_preload()/,/^}}/p;/^_compose_project_name()/,/^}}/p;/^_compose_postgres_volumes()/,/^}}/p;/^_postgres_volume_fingerprint()/,/^}}/p;/^_age_free_marker_path()/,/^}}/p;/^_is_age_free_marked()/,/^}}/p;/^_mark_age_free()/,/^}}/p;/^_clear_age_free_marker()/,/^}}/p;/^_container_postgres_mounts_match_config()/,/^}}/p;/^_verify_existing_container_mounts_for_swap()/,/^}}/p;/^_db_has_age_extension()/,/^}}/p;/^_db_has_age_preload()/,/^}}/p;/^_backup_hint()/,/^}}/p;/^_migrate_quiesced()/,/^}}/p;/^_dialectic_frontier_advanced()/,/^}}/p;/^_recover_same_target_migration_failure()/,/^}}/p' "{CLI}")"
_container_postgres_mounts_match_config() {{ return 0; }}
_repo_root() {{ echo "{tmp_path}"; }}
_migration_db_url() {{ echo "postgresql://postgres:postgres@localhost:5432/governance"; }}
docker() {{
    case "$*" in
        "volume inspect"*) printf '%s|2026-12-28T00:00:00Z\\n' "{vol_name}"; return 0 ;;
    esac
    return 0
}}
_compose() {{
    printf 'compose %s\\n' "$*" >> "{events}"
    case "$*" in
        "config --format json")
            printf '%s\\n' '{cfg_json}'
            return 0
            ;;
        "ps --status running --services")
            if [ -f "{tmp_path}/stopped" ]; then
                printf 'postgres-age\\n'
            else
                printf 'postgres-age\\ngovernance-mcp\\n'
            fi
            return 0
            ;;
        "ps -a --services")
            printf 'postgres-age\\ngovernance-mcp\\n'
            return 0
            ;;
        "stop governance-mcp lease-plane")
            touch "{tmp_path}/stopped"
            return 0
            ;;
        *"SELECT COALESCE(MAX(version), 0)"*)
            echo 89
            return 0
            ;;
    esac
    return 0
}}
_migrations() {{ echo "1 pending migration (090)"; return 0; }}
_backup_db() {{ return 1; }}
_migrate_quiesced v5.4.0
rc=$?
printf 'rc=%d blocked=%s\\n' "$rc" "${{MIGRATION_AGE_SWAP_BLOCKED:-0}}" >> "{events}"
_recover_same_target_migration_failure v5.4.0
exit "$rc"
'''
    out = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=30)
    assert out.returncode == 1
    assert "Restarting the stack as it was" in out.stderr
    trace = events.read_text().splitlines()
    assert "rc=1 blocked=0" in trace
    assert "compose up -d --no-build --wait postgres-age governance-mcp" in trace


def test_migrate_quiesced_blocks_swap_when_age_extension_absent_but_preload_remains(tmp_path):
    """Even after DROP EXTENSION age CASCADE (has_age=f), _migrate_quiesced
    must refuse to swap the image if session_preload_libraries still references
    AGE (including ALTER ROLE ... IN DATABASE ... scope), and print all three
    RESET scopes."""
    (tmp_path / ".env").write_text("POSTGRES_USER=unitares-app\nPOSTGRES_DB=unitares-prod\n")
    events = tmp_path / "events.log"
    proj = tmp_path.name.lower()
    vol_name = f"{proj}_postgres-age-data"
    cfg_json = json.dumps({
        "name": proj,
        "services": {
            "governance-mcp": {"environment": {}},
            "postgres-age": {
                "volumes": [
                    {"type": "volume", "source": "postgres-age-data", "target": "/var/lib/postgresql"}
                ]
            }
        },
        "volumes": {"postgres-age-data": {"name": vol_name}},
    })
    marker = tmp_path / "state" / "no-age-verified" / f"{proj}.stamp"
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(
        "pgdata=/var/lib/postgresql/18/docker\n"
        f"{vol_name}|2026-12-28T00:00:00Z|/var/lib/postgresql\n"
    )
    script = f'''
export UNITARES_STATE_DIR="{tmp_path}/state"
eval "$(sed -n '/^_env_value()/,/^}}/p;/^_db_schema_version()/,/^}}/p;/^_wait_for_postgres()/,/^}}/p;/^_compose_postgres_meta()/,/^}}/p;/^_compose_has_age_preload()/,/^}}/p;/^_compose_project_name()/,/^}}/p;/^_compose_postgres_volumes()/,/^}}/p;/^_postgres_volume_fingerprint()/,/^}}/p;/^_age_free_marker_path()/,/^}}/p;/^_is_age_free_marked()/,/^}}/p;/^_mark_age_free()/,/^}}/p;/^_clear_age_free_marker()/,/^}}/p;/^_container_postgres_mounts_match_config()/,/^}}/p;/^_verify_existing_container_mounts_for_swap()/,/^}}/p;/^_db_has_age_extension()/,/^}}/p;/^_db_has_age_preload()/,/^}}/p;/^_backup_hint()/,/^}}/p;/^_migrate_quiesced()/,/^}}/p;/^_dialectic_frontier_advanced()/,/^}}/p;/^_recover_same_target_migration_failure()/,/^}}/p;/^_rollback_code()/,/^}}/p' "{CLI}")"
_container_postgres_mounts_match_config() {{ return 0; }}
_repo_root() {{ echo "{tmp_path}"; }}
_migration_db_url() {{ echo "postgresql://unitares-app:pw@localhost:5432/unitares-prod"; }}
docker() {{
    case "$*" in
        "volume inspect"*) printf '%s|2026-12-28T00:00:00Z\\n' "{vol_name}"; return 0 ;;
    esac
    return 0
}}
_compose() {{
    printf 'compose %s\\n' "$*" >> "{events}"
    case "$*" in
        "config --format json")
            printf '%s\\n' '{cfg_json}'
            return 0
            ;;
        "ps --status running --services"|"ps -a --services")
            printf 'postgres-age\\n'
            return 0
            ;;
        *"SELECT COALESCE(MAX(version), 0)"*)
            echo 89
            return 0
            ;;
        *"FROM pg_database WHERE datname"*)
            printf '{{"name":"governance","allow":true}}\\n'
            return 0
            ;;
        *"pg_extension WHERE extname = 'age'"*)
            echo f
            return 0
            ;;
        *"pg_db_role_setting"*)
            echo t
            return 0
            ;;
    esac
    return 0
}}
_migrations() {{ echo "No pending migrations"; return 0; }}
unset POSTGRES_USER POSTGRES_DB
_migrate_quiesced v5.3.0
rc=$?
printf 'rc=%d blocked=%s found=%s\\n' "$rc" "${{MIGRATION_AGE_SWAP_BLOCKED:-0}}" "${{MIGRATION_AGE_EXTENSION_FOUND:-0}}" >> "{events}"
_recover_same_target_migration_failure v5.3.0
exit "$rc"
'''
    out = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=30)
    assert out.returncode == 1
    assert "session_preload_libraries still references Apache AGE" in out.stderr
    assert 'ALTER DATABASE \\"unitares-prod\\" RESET session_preload_libraries; ALTER ROLE \\"unitares-app\\" RESET session_preload_libraries; ALTER ROLE \\"unitares-app\\" IN DATABASE \\"unitares-prod\\" RESET session_preload_libraries;' in out.stderr
    assert "Leaving postgres-age running on its current image" in out.stderr
    trace = events.read_text().splitlines()
    assert "rc=1 blocked=1 found=1" in trace
    assert not any("up -d --build --wait postgres-age" in line for line in trace)
    assert not marker.exists()


def test_cmd_start_does_not_mark_age_free_when_started_container_has_age(tmp_path):
    """On a fresh start (e.g. pulling a published v5.2.0 AGE image), cmd_start
    must NOT write the no-AGE stamp when the newly started container reports
    has_age='t'; and on an existing container it must also refuse when
    has_age='f' but session_preload_libraries still references AGE."""
    env, log = _fake_bin(tmp_path, launchd=False, compose=True, services="")
    repo, _ = _checkout_on_release(tmp_path)
    docker_bin = tmp_path / "bin" / "docker"
    docker_bin.write_text(
        docker_bin.read_text().replace(
            "\nexit 0\n",
            '\ncase "$*" in *"FROM pg_database WHERE datname"*) printf \'{"name":"governance","allow":true}\\n\'; exit 0 ;; '
            '*"pg_extension WHERE extname = \'age\'"*) echo t; exit 0 ;; '
            '*"pg_db_role_setting"*) echo f; exit 0 ;; esac\nexit 0\n',
        )
    )
    docker_bin.chmod(0o755)
    marker = tmp_path / "state" / "no-age-verified" / f"{repo.name.lower()}.stamp"

    fresh = subprocess.run(
        [str(repo / "scripts" / "unitares"), "start"],
        env=env, capture_output=True, text=True, timeout=60,
    )
    assert fresh.returncode == 0, fresh.stderr
    assert not marker.exists()

    # Now an existing container with age extension absent (f) but age preload present (t):
    preload_dir = tmp_path / "preload_case"
    preload_dir.mkdir()
    env2, log2 = _fake_bin(preload_dir, launchd=False, compose=True, services="postgres-age")
    docker_bin2 = tmp_path / "preload_case" / "bin" / "docker"
    docker_bin2.write_text(
        docker_bin2.read_text().replace(
            "\nexit 0\n",
            '\ncase "$*" in *"ps --status running --services"*) printf \'postgres-age\\n\'; exit 0 ;; '
            '*"FROM pg_database WHERE datname"*) printf \'{"name":"governance","allow":true}\\n\'; exit 0 ;; '
            '*"pg_extension WHERE extname = \'age\'"*) echo f; exit 0 ;; '
            '*"pg_db_role_setting"*) echo t; exit 0 ;; esac\nexit 0\n',
        )
    )
    docker_bin2.chmod(0o755)
    preload_res = subprocess.run(
        [str(repo / "scripts" / "unitares"), "start"],
        env=env2, capture_output=True, text=True, timeout=60,
    )
    assert preload_res.returncode == 1
    assert "session_preload_libraries still references Apache AGE" in preload_res.stderr
    assert " up " not in log2.read_text()


def test_guard_detects_overlay_project_name_and_external_volume_without_labels(tmp_path):
    """Compose overlays with top-level `name: production` and externally named
    volumes (no Compose labels, name distinct from `<dir>_postgres-age-data`)
    must be resolved via `_compose config --format json` + `docker volume inspect`,
    and a failing `compose config --format json` must fail closed."""
    env, log = _fake_bin(tmp_path, launchd=False, compose=True, services="")
    repo, remote = _checkout_on_release(tmp_path)
    env["UNITARES_UPDATE_REMOTE"] = str(remote)
    cfg_json = json.dumps({
        "name": "production",
        "services": {
            "governance-mcp": {"environment": {}},
            "postgres-age": {
                "volumes": [
                    {"type": "volume", "source": "ext-pg-data", "target": "/var/lib/postgresql"}
                ]
            }
        },
        "volumes": {
            "ext-pg-data": {"external": True, "name": "prod-external-pg"},
        },
    })
    fail_cfg = tmp_path / "fail_config"
    docker_bin = tmp_path / "bin" / "docker"
    docker_bin.write_text(
        "#!/bin/sh\n"
        f"echo \"$*\" >> {log}\n"
        "[ \"$1 $2\" = \"compose version\" ] && exit 0\n"
        f'case "$*" in *"config --format json"*)\n'
        f'  if [ -f "{fail_cfg}" ]; then exit 1; fi\n'
        f"  printf '%s\\n' '{cfg_json}'; exit 0 ;;\n"
        '  "volume inspect"*)\n'
        '    case "$*" in *prod-external-pg*) printf \'prod-external-pg|2026-12-28T00:00:00Z\\n\'; exit 0 ;; *)\n'
        '      echo "Error response from daemon: no such volume" >&2; exit 1 ;; esac ;;\n'
        "esac\nexit 0\n"
    )
    docker_bin.chmod(0o755)
    env.pop("UNITARES_AGE_VOLUME_VERIFIED", None)

    # 1) `unitares start` detects `prod-external-pg` (ignoring repo dir basename!) and fails closed.
    start_res = subprocess.run(
        [str(repo / "scripts" / "unitares"), "start"],
        env=env, capture_output=True, text=True, timeout=60,
    )
    assert start_res.returncode == 1
    assert "persistent postgres-age volume already exists (prod-external-pg)" in start_res.stderr
    assert " up " not in log.read_text()

    # 2) `unitares update --to v1.0.0 --yes` also reaches the guard and fails closed.
    log.unlink(missing_ok=True)
    upd_res = subprocess.run(
        [str(repo / "scripts" / "unitares"), "update", "--to", "v1.0.0", "--yes"],
        env=env, capture_output=True, text=True, timeout=60,
    )
    assert upd_res.returncode == 1
    assert "Start one with: unitares start" not in upd_res.stderr
    assert "persistent postgres-age volume already exists (prod-external-pg)" in upd_res.stderr
    assert " up " not in log.read_text()

    # 3) If `compose config --format json` fails, both `start` and `update` fail closed.
    fail_cfg.write_text("1")
    log.unlink(missing_ok=True)
    fail_start = subprocess.run(
        [str(repo / "scripts" / "unitares"), "start"],
        env=env, capture_output=True, text=True, timeout=60,
    )
    assert fail_start.returncode == 1
    assert "could not inspect Docker Compose configuration or Docker volumes" in fail_start.stderr
    assert " up " not in log.read_text()


def test_replaced_volume_with_new_created_at_invalidates_no_age_stamp(tmp_path):
    """A stamp is bound to `Name|CreatedAt`: deleting and recreating/restoring
    the volume under the same name produces a new CreatedAt and must fail closed."""
    env, log = _fake_bin(tmp_path, launchd=False, compose=True, services="postgres-age")
    repo, _ = _checkout_on_release(tmp_path)
    proj = repo.name.lower()
    vol_name = f"{proj}_postgres-age-data"
    cfg_json = json.dumps({
        "name": proj,
        "services": {
            "governance-mcp": {"environment": {}},
            "postgres-age": {
                "volumes": [
                    {"type": "volume", "source": "postgres-age-data", "target": "/var/lib/postgresql"}
                ]
            }
        },
        "volumes": {"postgres-age-data": {"name": vol_name}},
    })
    container_state = tmp_path / "container_present"
    container_state.write_text("1")
    created_at_file = tmp_path / "created_at"
    created_at_file.write_text("2026-12-28T00:00:00Z")

    mounts_json = json.dumps({
        "Mounts": [{"Type": "volume", "Name": vol_name, "Destination": "/var/lib/postgresql"}],
        "Config": {"Env": ["PGDATA=/var/lib/postgresql/18/docker"]},
    })
    docker_bin = tmp_path / "bin" / "docker"
    docker_bin.write_text(
        "#!/bin/sh\n"
        f"echo \"$*\" >> {log}\n"
        "[ \"$1 $2\" = \"compose version\" ] && exit 0\n"
        f'case "$*" in '
        f'*"config --format json"*) printf \'%s\\n\' \'{cfg_json}\'; exit 0 ;; '
        f'*"ps -a --services"*) if [ -f "{container_state}" ]; then printf \'postgres-age\\ngovernance-mcp\\n\'; fi; exit 0 ;; '
        f'*"ps --status running --services"*) if [ -f "{container_state}" ]; then printf \'postgres-age\\n\'; fi; exit 0 ;; '
        f'*"ps -a -q postgres-age"*) if [ -f "{container_state}" ]; then printf \'cid-pg\\n\'; fi; exit 0 ;; '
        f'"inspect --format"*Mounts*) printf \'%s\\n\' \'{mounts_json}\'; exit 0 ;; '
        f'"volume inspect"*) printf \'%s|%s\\n\' "{vol_name}" "$(cat "{created_at_file}")"; exit 0 ;; '
        '*"FROM pg_database WHERE datname"*) printf \'{"name":"governance","allow":true}\\n\'; exit 0 ;; '
        '*"pg_extension WHERE extname = \'age\'"*) echo f; exit 0 ;; '
        '*"pg_db_role_setting"*) echo f; exit 0 ;; '
        "esac\nexit 0\n"
    )
    docker_bin.chmod(0o755)
    env.pop("UNITARES_AGE_VOLUME_VERIFIED", None)

    # 1) Verify AGE-free on original volume (CreatedAt T1) -> writes bound stamp.
    res1 = subprocess.run(
        [str(repo / "scripts" / "unitares"), "start"],
        env=env, capture_output=True, text=True, timeout=60,
    )
    assert res1.returncode == 0, res1.stderr

    # 2) `docker compose down` with SAME volume (T1) -> stamp matches -> succeeds.
    container_state.unlink()
    log.unlink(missing_ok=True)
    res2 = subprocess.run(
        [str(repo / "scripts" / "unitares"), "start"],
        env=env, capture_output=True, text=True, timeout=60,
    )
    assert res2.returncode == 0, res2.stderr
    assert "up -d --wait" in log.read_text()

    # 3) Replace volume with a new CreatedAt (T2, e.g. restored from AGE backup) -> fails closed!
    created_at_file.write_text("2026-12-29T12:34:56Z")
    log.unlink(missing_ok=True)
    res3 = subprocess.run(
        [str(repo / "scripts" / "unitares"), "start"],
        env=env, capture_output=True, text=True, timeout=60,
    )
    assert res3.returncode == 1
    assert f"persistent postgres-age volume already exists ({vol_name})" in res3.stderr
    assert " up " not in log.read_text()


@pytest.mark.asyncio
async def test_live_postgres_executes_age_extension_and_preload_probe_sql(tmp_path):
    """Extract the exact bash-expanded SQL from _db_has_age_extension and
    _db_has_age_preload (both primary pg_db_role_setting/pg_settings query and
    superuser pg_file_settings query) in scripts/unitares and execute ALL
    against live PostgreSQL (governance_test) to catch SQL syntax, bash-quoting,
    or non-superuser permission bugs."""
    if not can_connect_to_test_db():
        pytest.skip("governance_test PostgreSQL database is not reachable")

    import asyncpg

    captured = tmp_path / "captured_sql.json"
    script = f'''
eval "$(sed -n '/^_db_has_age_extension()/,/^}}/p;/^_db_has_age_preload()/,/^}}/p' "{CLI}")"
_migration_db_url() {{ echo "postgresql://postgres:postgres@localhost:5432/governance"; }}
_compose() {{
    python3 -c '
import json, pathlib, sys
p = pathlib.Path(sys.argv[1])
args = sys.argv[2:]
idx = args.index("-Atqc")
items = json.loads(p.read_text()) if p.exists() else []
items.append(args[idx + 1])
p.write_text(json.dumps(items))
' "{captured}" "$@"
    case "$*" in
        *"FROM pg_database WHERE datname"*) printf '{{"name":"governance","allow":true}}\n' ;;
        *"pg_db_role_setting"*) echo c ;;
        *) echo f ;;
    esac
}}
_db_has_age_extension >/dev/null
_db_has_age_preload >/dev/null
'''
    out = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    queries = json.loads(captured.read_text())
    assert len(queries) == 4
    db_list_sql, ext_sql, preload_sql, file_sql = queries
    assert "pg_database" in db_list_sql and "template0" in db_list_sql
    assert "shared_preload_libraries" in preload_sql
    assert "source <> 'command line'" in preload_sql
    assert "current_user" not in preload_sql and "current_database()" not in preload_sql
    assert "pg_file_settings" in file_sql and "shared_preload_libraries" in file_sql

    conn = await asyncpg.connect(TEST_DB_URL)
    try:
        db_list_rows = await conn.fetch(db_list_sql)
        assert len(db_list_rows) >= 1
        parsed_dbs = [json.loads(r[0]) for r in db_list_rows]
        assert all(
            isinstance(d.get("name"), str) and d["name"] != "template0" and isinstance(d.get("allow"), bool)
            for d in parsed_dbs
        ), parsed_dbs
        ext_val = await conn.fetchval(ext_sql)
        assert isinstance(ext_val, bool), f"expected bool from {ext_sql!r}, got {ext_val!r}"
        preload_val = await conn.fetchval(preload_sql)
        assert preload_val in ("t", "f", "c"), f"unexpected preload probe result: {preload_val!r}"
        if preload_val == "c":
            file_val = await conn.fetchval(file_sql)
            assert isinstance(file_val, bool), f"expected bool from {file_sql!r}, got {file_val!r}"
        # If connected as superuser, verify preload_sql also succeeds as a
        # non-superuser role AND detects session_preload_libraries='age' set on
        # ANY other role in pg_db_role_setting (inside a rolled-back transaction).
        is_super = await conn.fetchval(
            "SELECT rolsuper FROM pg_roles WHERE rolname = current_user"
        )
        if is_super:
            async with conn.transaction():
                await conn.execute("SET LOCAL ROLE pg_read_all_stats")
                non_super_val = await conn.fetchval(preload_sql)
                assert non_super_val in ("t", "f")

            for preload_val_case in ("age", "age.so", "$libdir/age.so"):
                tr = conn.transaction()
                await tr.start()
                try:
                    await conn.execute("CREATE ROLE unitares_other_age_role")
                    await conn.execute(
                        f"ALTER ROLE unitares_other_age_role SET session_preload_libraries = '{preload_val_case}'"
                    )
                    assert await conn.fetchval(preload_sql) == "t"
                    await conn.execute("SET LOCAL ROLE pg_read_all_stats")
                    assert await conn.fetchval(preload_sql) == "t"
                finally:
                    await tr.rollback()
    finally:
        await conn.close()


def test_guard_formats_multiple_volumes_and_blocks_pg_file_settings_shared_preload(tmp_path):
    """Multi-volume error output uses ', ' consistently (not alternating ',' and ' '),
    and _db_has_age_preload blocks when query 1 returns 'c' and pg_file_settings
    reports shared_preload_libraries='age' ('t')."""
    env, log = _fake_bin(tmp_path, launchd=False, compose=True, services="")
    repo, _ = _checkout_on_release(tmp_path)
    cfg_json = json.dumps({
        "name": "multi",
        "services": {
            "governance-mcp": {"environment": {}},
            "postgres-age": {
                "volumes": [
                    {"type": "volume", "source": "vol-a", "target": "/var/lib/postgresql"},
                    {"type": "volume", "source": "vol-b", "target": "/var/lib/postgresql/wal"},
                    {"type": "volume", "source": "vol-c", "target": "/var/lib/postgresql/ts"},
                ]
            }
        },
        "volumes": {
            "vol-a": {"external": True, "name": "pg-vol-a"},
            "vol-b": {"external": True, "name": "pg-vol-b"},
            "vol-c": {"external": True, "name": "pg-vol-c"},
        },
    })
    docker_bin = tmp_path / "bin" / "docker"
    docker_bin.write_text(
        "#!/bin/sh\n"
        f"echo \"$*\" >> {log}\n"
        "[ \"$1 $2\" = \"compose version\" ] && exit 0\n"
        f'case "$*" in *"config --format json"*) printf \'%s\\n\' \'{cfg_json}\'; exit 0 ;; '
        '"volume inspect"*) '
        '  for v in pg-vol-a pg-vol-b pg-vol-c; do '
        '    case "$*" in *"$v"*) printf \'%s|2026-12-28T00:00:00Z\\n\' "$v"; exit 0 ;; esac; '
        '  done; echo "Error: no such volume" >&2; exit 1 ;; esac\nexit 0\n'
    )
    docker_bin.chmod(0o755)
    env.pop("UNITARES_AGE_VOLUME_VERIFIED", None)

    res = subprocess.run(
        [str(repo / "scripts" / "unitares"), "start"],
        env=env, capture_output=True, text=True, timeout=60,
    )
    assert res.returncode == 1
    assert "persistent postgres-age volume already exists (pg-vol-a, pg-vol-b, pg-vol-c)." in res.stderr

    # Verify _db_has_age_preload returns 't' when query 1 yields 'c' and pg_file_settings yields 't'.
    script = f'''
eval "$(sed -n '/^_db_has_age_preload()/,/^}}/p' "{CLI}")"
_migration_db_url() {{ echo "postgresql://postgres:postgres@localhost:5432/governance"; }}
_compose() {{
    case "$*" in
        *"pg_db_role_setting"*) echo c ;;
        *"pg_file_settings"*) echo t ;;
        *) return 2 ;;
    esac
}}
_db_has_age_preload
'''
    preload_out = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=30)
    assert preload_out.returncode == 0, preload_out.stderr
    assert preload_out.stdout.strip() == "t"


def test_guard_protects_bind_mounted_postgres_data_dir_and_invalidates_stamp_on_replace(tmp_path):
    """A bind mount targeting /var/lib/postgresql/data must be treated as fresh
    only when missing/empty, blocked before `compose up` when non-empty and
    unverified, allowed after `compose down` when its bind fingerprint matches
    the stamp, and fail-closed again if PG_VERSION is replaced."""
    env, log = _fake_bin(tmp_path, launchd=False, compose=True, services="")
    repo, _ = _checkout_on_release(tmp_path)
    bind_dir = tmp_path / "srv_pgdata"
    bind_dir.mkdir()
    proj = repo.name.lower()
    cfg_json = json.dumps({
        "name": proj,
        "services": {
            "governance-mcp": {"environment": {}},
            "postgres-age": {
                "volumes": [
                    {"type": "bind", "source": str(bind_dir), "target": "/var/lib/postgresql/data"},
                    {"type": "bind", "source": str(repo / "db" / "postgres"), "target": "/docker-entrypoint-initdb.d/unitares"},
                ]
            }
        },
        "volumes": {},
    })
    container_state = tmp_path / "container_present"
    mounts_json = json.dumps({
        "Mounts": [
            {"Type": "bind", "Source": str(bind_dir), "Destination": "/var/lib/postgresql/data"},
            {"Type": "bind", "Source": str(repo / "db" / "postgres"), "Destination": "/docker-entrypoint-initdb.d/unitares"},
        ],
        "Config": {"Env": ["PGDATA=/var/lib/postgresql/18/docker"]},
    })
    docker_bin = tmp_path / "bin" / "docker"
    docker_bin.write_text(
        "#!/bin/sh\n"
        f"echo \"$*\" >> {log}\n"
        "[ \"$1 $2\" = \"compose version\" ] && exit 0\n"
        f'case "$*" in '
        f'*"config --format json"*) printf \'%s\\n\' \'{cfg_json}\'; exit 0 ;; '
        f'*"ps -a --services"*) if [ -f "{container_state}" ]; then printf \'postgres-age\\ngovernance-mcp\\n\'; fi; exit 0 ;; '
        f'*"ps --status running --services"*) if [ -f "{container_state}" ]; then printf \'postgres-age\\n\'; fi; exit 0 ;; '
        f'*"ps -a -q postgres-age"*) if [ -f "{container_state}" ]; then printf \'cid-pg\\n\'; fi; exit 0 ;; '
        f'"inspect --format"*Mounts*) printf \'%s\\n\' \'{mounts_json}\'; exit 0 ;; '
        '*"FROM pg_database WHERE datname"*) printf \'{"name":"governance","allow":true}\\n\'; exit 0 ;; '
        '*"pg_extension WHERE extname = \'age\'"*) echo f; exit 0 ;; '
        '*"pg_db_role_setting"*) echo f; exit 0 ;; '
        "esac\nexit 0\n"
    )
    docker_bin.chmod(0o755)
    env.pop("UNITARES_AGE_VOLUME_VERIFIED", None)

    # 1) Empty bind dir -> fresh install -> allowed.
    empty_res = subprocess.run(
        [str(repo / "scripts" / "unitares"), "start"],
        env=env, capture_output=True, text=True, timeout=60,
    )
    assert empty_res.returncode == 0, empty_res.stderr
    assert "up -d --wait" in log.read_text()

    # 2) Non-empty bind dir with PG_VERSION (no container, no stamp) -> blocked!
    pg_version = bind_dir / "PG_VERSION"
    pg_version.write_text("17\n")
    log.unlink(missing_ok=True)
    blocked_res = subprocess.run(
        [str(repo / "scripts" / "unitares"), "start"],
        env=env, capture_output=True, text=True, timeout=60,
    )
    assert blocked_res.returncode == 1
    assert f"bind:{os.path.realpath(bind_dir)}" in blocked_res.stderr
    assert " up " not in log.read_text()

    # 3) Running container verifies has_age=f & has_age_preload=f -> writes bind fingerprint stamp.
    container_state.write_text("1")
    log.unlink(missing_ok=True)
    ok_res = subprocess.run(
        [str(repo / "scripts" / "unitares"), "start"],
        env=env, capture_output=True, text=True, timeout=60,
    )
    assert ok_res.returncode == 0, ok_res.stderr
    marker = tmp_path / "state" / "no-age-verified" / f"{proj}.stamp"
    assert marker.exists()
    marker_lines = marker.read_text().strip().splitlines()
    assert marker_lines[0] == "pgdata=/var/lib/postgresql/18/docker"
    assert marker_lines[1].startswith(f"bind|{os.path.realpath(bind_dir)}|/var/lib/postgresql/data|pgv:")

    # 4) `docker compose down` with SAME bind dir -> stamp matches -> succeeds.
    container_state.unlink()
    log.unlink(missing_ok=True)
    down_res = subprocess.run(
        [str(repo / "scripts" / "unitares"), "start"],
        env=env, capture_output=True, text=True, timeout=60,
    )
    assert down_res.returncode == 0, down_res.stderr
    assert "up -d --wait" in log.read_text()

    # 5) Replace PG_VERSION (new inode/mtime, e.g. restored from AGE backup) -> stamp invalidated -> blocked!
    pg_version.unlink()
    pg_version.write_text("17\n")
    st = os.stat(pg_version)
    os.utime(pg_version, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000_000))
    log.unlink(missing_ok=True)
    replaced_res = subprocess.run(
        [str(repo / "scripts" / "unitares"), "start"],
        env=env, capture_output=True, text=True, timeout=60,
    )
    assert replaced_res.returncode == 1
    assert f"bind:{os.path.realpath(bind_dir)}" in replaced_res.stderr
    assert " up " not in log.read_text()


def test_guard_refuses_when_overlay_switches_container_to_different_existing_volume(tmp_path):
    """If the running postgres-age container mounts `vol-old` (which reports
    has_age=f) while the active Compose overlay configures a DIFFERENT existing
    volume `vol-new-age`, both `unitares start` and `unitares update` must
    refuse fail-closed WITHOUT stamping `vol-new-age` or running `compose up`."""
    env, log = _fake_bin(tmp_path, launchd=False, compose=True, services="postgres-age\ngovernance-mcp")
    repo, remote = _checkout_on_release(tmp_path)
    env["UNITARES_UPDATE_REMOTE"] = str(remote)
    proj = repo.name.lower()
    cfg_json = json.dumps({
        "name": proj,
        "services": {
            "governance-mcp": {"environment": {}},
            "postgres-age": {
                "volumes": [
                    {"type": "volume", "source": "postgres-age-data", "target": "/var/lib/postgresql"}
                ]
            }
        },
        "volumes": {"postgres-age-data": {"external": True, "name": "vol-new-age"}},
    })
    actual_mounts_json = json.dumps({
        "Mounts": [{"Type": "volume", "Name": "vol-old", "Destination": "/var/lib/postgresql"}],
        "Config": {"Env": ["PGDATA=/var/lib/postgresql/18/docker"]},
    })
    docker_bin = tmp_path / "bin" / "docker"
    docker_bin.write_text(
        "#!/bin/sh\n"
        f"echo \"$*\" >> {log}\n"
        "[ \"$1 $2\" = \"compose version\" ] && exit 0\n"
        f'case "$*" in '
        f'*"config --format json"*) printf \'%s\\n\' \'{cfg_json}\'; exit 0 ;; '
        '*"ps -a --services"*) printf \'postgres-age\\ngovernance-mcp\\n\'; exit 0 ;; '
        '*"ps --status running --services"*) printf \'postgres-age\\n\'; exit 0 ;; '
        '*"ps -a -q postgres-age"*) printf \'cid-pg\\n\'; exit 0 ;; '
        f'"inspect --format"*Mounts*) printf \'%s\\n\' \'{actual_mounts_json}\'; exit 0 ;; '
        '"volume inspect"*) '
        '  case "$*" in *vol-new-age*) printf \'vol-new-age|2026-12-28T00:00:00Z\\n\'; exit 0 ;; '
        '  *) echo "Error: no such volume" >&2; exit 1 ;; esac ;; '
        '*"SELECT COALESCE(MAX(version), 0)"*) echo 89; exit 0 ;; '
        '*"FROM pg_database WHERE datname"*) printf \'{"name":"governance","allow":true}\\n\'; exit 0 ;; '
        '*"pg_extension WHERE extname = \'age\'"*) echo f; exit 0 ;; '
        '*"pg_db_role_setting"*) echo f; exit 0 ;; '
        "esac\nexit 0\n"
    )
    docker_bin.chmod(0o755)
    (repo / "scripts" / "dev").mkdir(parents=True, exist_ok=True)
    (repo / "scripts" / "dev" / "apply_migrations.py").write_text("print('No pending migrations')\n")
    env.pop("UNITARES_AGE_VOLUME_VERIFIED", None)
    marker = tmp_path / "state" / "no-age-verified" / f"{proj}.stamp"

    # 1) `unitares start` refuses and does NOT stamp `vol-new-age`.
    start_res = subprocess.run(
        [str(repo / "scripts" / "unitares"), "start"],
        env=env, capture_output=True, text=True, timeout=60,
    )
    assert start_res.returncode == 1
    assert "differ from the existing container's actual mount(s)" in start_res.stderr
    assert " up " not in log.read_text()
    assert not marker.exists()

    # 2) `unitares update --to v1.0.0 --yes` also refuses before swapping and does NOT stamp.
    log.unlink(missing_ok=True)
    upd_res = subprocess.run(
        [str(repo / "scripts" / "unitares"), "update", "--to", "v1.0.0", "--yes"],
        env=env, capture_output=True, text=True, timeout=60,
    )
    assert upd_res.returncode == 1
    assert "differ from the existing container's actual mount(s)" in upd_res.stderr
    assert " up " not in log.read_text()
    assert not marker.exists()


def test_update_unconditionally_refuses_postgres_mount_or_pgdata_change_even_when_stamped_or_verified(
    tmp_path,
):
    """During `unitares update`, if the pre-existing postgres-age container mounts
    volume A (or PGDATA A) while Compose selects volume B (or PGDATA B),
    _migrate_quiesced must refuse unconditionally BEFORE backup, migrations, or
    recreating onto B — even when B has an AGE-free stamp, even when
    UNITARES_AGE_VOLUME_VERIFIED=1, and even when B is a fresh nonexistent volume."""
    env, log = _fake_bin(tmp_path, launchd=False, compose=True, services="postgres-age\ngovernance-mcp")
    repo, remote = _checkout_on_release(tmp_path)
    env["UNITARES_UPDATE_REMOTE"] = str(remote)
    proj = repo.name.lower()
    cfg_file = tmp_path / "cfg.json"
    mig_ran = tmp_path / "mig_ran"

    actual_mounts_json = json.dumps({
        "Mounts": [{"Type": "volume", "Name": "vol-a", "Destination": "/var/lib/postgresql"}],
        "Config": {"Env": ["PGDATA=/var/lib/postgresql/18/docker"]},
    })
    docker_bin = tmp_path / "bin" / "docker"
    docker_bin.write_text(
        "#!/bin/sh\n"
        f"echo \"$*\" >> {log}\n"
        "[ \"$1 $2\" = \"compose version\" ] && exit 0\n"
        'case "$*" in '
        f'*"config --format json"*) cat "{cfg_file}"; exit 0 ;; '
        '*"ps -a --services"*) printf \'postgres-age\\ngovernance-mcp\\n\'; exit 0 ;; '
        '*"ps --status running --services"*) printf \'postgres-age\\n\'; exit 0 ;; '
        '*"ps -a -q postgres-age"*) printf \'cid-pg\\n\'; exit 0 ;; '
        f'"inspect --format"*Mounts*) printf \'%s\\n\' \'{actual_mounts_json}\'; exit 0 ;; '
        '"volume inspect"*) '
        '  case "$*" in '
        '    *vol-b-stamped*) printf \'vol-b-stamped|2026-12-28T00:00:00Z\\n\'; exit 0 ;; '
        '    *vol-a*) printf \'vol-a|2026-12-28T00:00:00Z\\n\'; exit 0 ;; '
        '    *) echo "Error: no such volume" >&2; exit 1 ;; '
        '  esac ;; '
        '*"SELECT COALESCE(MAX(version), 0)"*) echo 89; exit 0 ;; '
        '*"FROM pg_database WHERE datname"*) printf \'{"name":"governance","allow":true}\\n\'; exit 0 ;; '
        '*"pg_extension WHERE extname = \'age\'"*) echo f; exit 0 ;; '
        '*"pg_db_role_setting"*) echo f; exit 0 ;; '
        "esac\nexit 0\n"
    )
    docker_bin.chmod(0o755)
    (repo / "scripts" / "dev").mkdir(parents=True, exist_ok=True)
    (repo / "scripts" / "dev" / "apply_migrations.py").write_text(
        f"from pathlib import Path\nPath({str(mig_ran)!r}).write_text('ran')\nprint('1 pending migration')\n"
    )
    marker = tmp_path / "state" / "no-age-verified" / f"{proj}.stamp"
    marker.parent.mkdir(parents=True, exist_ok=True)

    # 1. Volume B HAS a valid AGE-free stamp AND UNITARES_AGE_VOLUME_VERIFIED=1 -> STILL REFUSED!
    cfg_file.write_text(json.dumps({
        "name": proj,
        "services": {
            "governance-mcp": {"environment": {}},
            "postgres-age": {
                "volumes": [
                    {"type": "volume", "source": "postgres-age-data", "target": "/var/lib/postgresql"}
                ]
            }
        },
        "volumes": {"postgres-age-data": {"external": True, "name": "vol-b-stamped"}},
    }))
    marker.write_text(
        "pgdata=/var/lib/postgresql/18/docker\n"
        "vol-b-stamped|2026-12-28T00:00:00Z|/var/lib/postgresql\n"
    )
    env["UNITARES_AGE_VOLUME_VERIFIED"] = "1"
    log.unlink(missing_ok=True)
    mig_ran.unlink(missing_ok=True)
    res_stamped = subprocess.run(
        [str(repo / "scripts" / "unitares"), "update", "--to", "v1.0.0", "--yes"],
        env=env, capture_output=True, text=True, timeout=60,
    )
    assert res_stamped.returncode == 1
    assert "Refusing to switch PostgreSQL data stores during 'unitares update'" in res_stamped.stderr
    assert not mig_ran.exists(), "must refuse before running migrations on volume A"
    assert " up " not in log.read_text(), f"must never invoke compose up on mismatch:\n{log.read_text()}"

    # 2. Volume B is a fresh nonexistent volume -> STILL REFUSED during `unitares update`!
    cfg_file.write_text(json.dumps({
        "name": proj,
        "services": {
            "governance-mcp": {"environment": {}},
            "postgres-age": {
                "volumes": [
                    {"type": "volume", "source": "postgres-age-data", "target": "/var/lib/postgresql"}
                ]
            }
        },
        "volumes": {"postgres-age-data": {"external": True, "name": "vol-fresh"}},
    }))
    log.unlink(missing_ok=True)
    mig_ran.unlink(missing_ok=True)
    res_fresh = subprocess.run(
        [str(repo / "scripts" / "unitares"), "update", "--to", "v1.0.0", "--yes"],
        env=env, capture_output=True, text=True, timeout=60,
    )
    assert res_fresh.returncode == 1
    assert "Refusing to switch PostgreSQL data stores during 'unitares update'" in res_fresh.stderr
    assert not mig_ran.exists()
    assert " up " not in log.read_text()

    # 3. Same volume A, but Compose changes PGDATA -> STILL REFUSED even with UNITARES_AGE_VOLUME_VERIFIED=1!
    cfg_file.write_text(json.dumps({
        "name": proj,
        "services": {
            "governance-mcp": {"environment": {}},
            "postgres-age": {
                "environment": {"PGDATA": "/var/lib/postgresql/other"},
                "volumes": [
                    {"type": "volume", "source": "postgres-age-data", "target": "/var/lib/postgresql"}
                ],
            }
        },
        "volumes": {"postgres-age-data": {"external": True, "name": "vol-a"}},
    }))
    log.unlink(missing_ok=True)
    mig_ran.unlink(missing_ok=True)
    res_pgdata = subprocess.run(
        [str(repo / "scripts" / "unitares"), "update", "--to", "v1.0.0", "--yes"],
        env=env, capture_output=True, text=True, timeout=60,
    )
    assert res_pgdata.returncode == 1
    assert "Refusing to switch PostgreSQL data stores during 'unitares update'" in res_pgdata.stderr
    assert not mig_ran.exists()
    assert " up " not in log.read_text()


@pytest.mark.parametrize(
    "override_fields",
    [
        {"command": ["postgres", "-c", "shared_preload_libraries=age"]},
        {"command": ["postgres", "-c", "shared_preload_libraries=age.so"]},
        {"command": ["postgres", "-c", "shared_preload_libraries=pg_stat_statements,age"]},
        {"command": ["postgres", "-cshared_preload_libraries=$libdir/age"]},
        {"command": ["postgres", "-cshared_preload_libraries=$libdir/age.so"]},
        {"command": ["postgres", "--session_preload_libraries=age"]},
        {"entrypoint": "sh -c \"exec docker-entrypoint.sh postgres -c shared_preload_libraries='pg_stat_statements, age'\""},
    ],
)
def test_compose_preload_guard_blocks_override_command_or_entrypoint_with_age(
    tmp_path, override_fields
):
    """If a Compose override passes an Apache AGE preload flag in postgres-age
    command or entrypoint, both `unitares start` and `unitares update` must
    fail closed before `compose up` and never write the no-AGE stamp."""
    env, log = _fake_bin(tmp_path, launchd=False, compose=True, services="postgres-age\ngovernance-mcp")
    repo, remote = _checkout_on_release(tmp_path)
    env["UNITARES_UPDATE_REMOTE"] = str(remote)
    proj = repo.name.lower()
    vol_name = f"{proj}_postgres-age-data"
    pg_service = {
        "volumes": [
            {"type": "volume", "source": "postgres-age-data", "target": "/var/lib/postgresql"}
        ],
        **override_fields,
    }
    cfg_json = json.dumps({
        "name": proj,
        "services": {"governance-mcp": {"environment": {}}, "postgres-age": pg_service},
        "volumes": {"postgres-age-data": {"name": vol_name}},
    })
    mounts_json = json.dumps({
        "Mounts": [{"Type": "volume", "Name": vol_name, "Destination": "/var/lib/postgresql"}],
        "Config": {"Env": ["PGDATA=/var/lib/postgresql/18/docker"]},
    })
    cfg_file = tmp_path / "cfg.json"
    cfg_file.write_text(cfg_json)
    mounts_file = tmp_path / "mounts.json"
    mounts_file.write_text(mounts_json)
    docker_bin = tmp_path / "bin" / "docker"
    docker_bin.write_text(
        "#!/bin/sh\n"
        f"echo \"$*\" >> {log}\n"
        "[ \"$1 $2\" = \"compose version\" ] && exit 0\n"
        f'case "$*" in '
        f'*"config --format json"*) cat "{cfg_file}"; exit 0 ;; '
        '*"ps -a --services"*) printf \'postgres-age\\ngovernance-mcp\\n\'; exit 0 ;; '
        '*"ps --status running --services"*) printf \'postgres-age\\n\'; exit 0 ;; '
        '*"ps -a -q postgres-age"*) printf \'cid-pg\\n\'; exit 0 ;; '
        f'"inspect --format"*Mounts*) cat "{mounts_file}"; exit 0 ;; '
        f'"volume inspect"*) printf \'%s|2026-12-28T00:00:00Z\\n\' "{vol_name}"; exit 0 ;; '
        '*"SELECT COALESCE(MAX(version), 0)"*) echo 89; exit 0 ;; '
        '*"FROM pg_database WHERE datname"*) printf \'{"name":"governance","allow":true}\\n\'; exit 0 ;; '
        '*"pg_extension WHERE extname = \'age\'"*) echo f; exit 0 ;; '
        '*"pg_db_role_setting"*) echo f; exit 0 ;; '
        "esac\nexit 0\n"
    )
    docker_bin.chmod(0o755)
    (repo / "scripts" / "dev").mkdir(parents=True, exist_ok=True)
    (repo / "scripts" / "dev" / "apply_migrations.py").write_text("print('No pending migrations')\n")
    marker = tmp_path / "state" / "no-age-verified" / f"{proj}.stamp"

    # 1) `unitares start` blocks before `compose up` and writes no stamp.
    start_res = subprocess.run(
        [str(repo / "scripts" / "unitares"), "start"],
        env=env, capture_output=True, text=True, timeout=60,
    )
    assert start_res.returncode == 1
    assert "still passes an Apache AGE preload flag in command/entrypoint" in start_res.stderr
    assert " up " not in log.read_text()
    assert not marker.exists()

    # 2) `unitares update --to v1.0.0 --yes` blocks before swapping and writes no stamp.
    log.unlink(missing_ok=True)
    upd_res = subprocess.run(
        [str(repo / "scripts" / "unitares"), "update", "--to", "v1.0.0", "--yes"],
        env=env, capture_output=True, text=True, timeout=60,
    )
    assert upd_res.returncode == 1
    assert "still passes an Apache AGE preload flag in command/entrypoint" in upd_res.stderr
    assert " up " not in log.read_text()
    assert not marker.exists()


def test_compose_preload_guard_allows_stock_image_cmd_and_non_age_extensions(tmp_path):
    """Stock image CMD (no Compose command override) and non-AGE extensions
    (like pg_stat_statements or my_age_ext) must NOT false-positive."""
    env, log = _fake_bin(tmp_path, launchd=False, compose=True, services="postgres-age\ngovernance-mcp")
    repo, _ = _checkout_on_release(tmp_path)
    proj = repo.name.lower()
    vol_name = f"{proj}_postgres-age-data"
    for cmd_override in (None, ["postgres", "-c", "shared_preload_libraries=pg_stat_statements,my_age_ext"]):
        pg_service = {
            "volumes": [
                {"type": "volume", "source": "postgres-age-data", "target": "/var/lib/postgresql"}
            ],
        }
        if cmd_override is not None:
            pg_service["command"] = cmd_override
        cfg_json = json.dumps({
            "name": proj,
            "services": {"governance-mcp": {"environment": {}}, "postgres-age": pg_service},
            "volumes": {"postgres-age-data": {"name": vol_name}},
        })
        mounts_json = json.dumps({
            "Mounts": [{"Type": "volume", "Name": vol_name, "Destination": "/var/lib/postgresql"}],
            "Config": {"Env": ["PGDATA=/var/lib/postgresql/18/docker"]},
        })
        docker_bin = tmp_path / "bin" / "docker"
        docker_bin.write_text(
            "#!/bin/sh\n"
            f"echo \"$*\" >> {log}\n"
            "[ \"$1 $2\" = \"compose version\" ] && exit 0\n"
            f'case "$*" in '
            f'*"config --format json"*) printf \'%s\\n\' \'{cfg_json}\'; exit 0 ;; '
            '*"ps -a --services"*) printf \'postgres-age\\ngovernance-mcp\\n\'; exit 0 ;; '
            '*"ps --status running --services"*) printf \'postgres-age\\n\'; exit 0 ;; '
            '*"ps -a -q postgres-age"*) printf \'cid-pg\\n\'; exit 0 ;; '
            f'"inspect --format"*Mounts*) printf \'%s\\n\' \'{mounts_json}\'; exit 0 ;; '
            f'"volume inspect"*) printf \'%s|2026-12-28T00:00:00Z\\n\' "{vol_name}"; exit 0 ;; '
            '*"FROM pg_database WHERE datname"*) printf \'{"name":"governance","allow":true}\\n\'; exit 0 ;; '
            '*"pg_extension WHERE extname = \'age\'"*) echo f; exit 0 ;; '
            '*"pg_db_role_setting"*) echo f; exit 0 ;; '
            "esac\nexit 0\n"
        )
        docker_bin.chmod(0o755)
        log.unlink(missing_ok=True)
        res = subprocess.run(
            [str(repo / "scripts" / "unitares"), "start"],
            env=env, capture_output=True, text=True, timeout=60,
        )
        assert res.returncode == 0, res.stderr
        assert "up -d --wait" in log.read_text()


def test_non_data_named_volumes_ignored_by_postgres_mount_guard(tmp_path):
    """Non-data named volumes on services.postgres-age (e.g. /etc/postgresql,
    /backups) must be filtered out identically in _compose_postgres_meta() and
    _container_postgres_mounts_match_config() so they never cause false mount
    mismatches in `unitares start` or `_migrate_quiesced`."""
    env, log = _fake_bin(tmp_path, launchd=False, compose=True, services="postgres-age\ngovernance-mcp")
    repo, _ = _checkout_on_release(tmp_path)
    proj = repo.name.lower()
    data_vol = f"{proj}_postgres-age-data"
    cfg_vol = f"{proj}_pg-config"
    backup_vol = f"{proj}_pg-backups"
    cfg_file = tmp_path / "cfg.json"
    cfg_file.write_text(json.dumps({
        "name": proj,
        "services": {
            "governance-mcp": {"environment": {}},
            "postgres-age": {
                "volumes": [
                    {"type": "volume", "source": "postgres-age-data", "target": "/var/lib/postgresql/data"},
                    {"type": "volume", "source": "pg-config", "target": "/etc/postgresql"},
                    {"type": "volume", "source": "pg-backups", "target": "/backups"},
                ],
            }
        },
        "volumes": {
            "postgres-age-data": {"name": data_vol},
            "pg-config": {"name": cfg_vol},
            "pg-backups": {"name": backup_vol},
        },
    }))
    mounts_file = tmp_path / "mounts.json"
    mounts_file.write_text(json.dumps({
        "Mounts": [
            {"Type": "volume", "Name": data_vol, "Destination": "/var/lib/postgresql/data"},
            {"Type": "volume", "Name": cfg_vol, "Destination": "/etc/postgresql"},
            {"Type": "volume", "Name": backup_vol, "Destination": "/backups"},
        ],
        "Config": {"Env": ["PGDATA=/var/lib/postgresql/18/docker"]},
    }))
    docker_bin = tmp_path / "bin" / "docker"
    docker_bin.write_text(
        "#!/bin/sh\n"
        f"echo \"$*\" >> {log}\n"
        "[ \"$1 $2\" = \"compose version\" ] && exit 0\n"
        'case "$*" in '
        f'*"config --format json"*) cat "{cfg_file}"; exit 0 ;; '
        '*"ps -a --services"*) printf \'postgres-age\\ngovernance-mcp\\n\'; exit 0 ;; '
        '*"ps --status running --services"*) printf \'postgres-age\\n\'; exit 0 ;; '
        '*"ps -a -q postgres-age"*) printf \'cid-pg\\n\'; exit 0 ;; '
        f'"inspect --format"*Mounts*) cat "{mounts_file}"; exit 0 ;; '
        f'"volume inspect"*{data_vol}*) printf \'%s|2026-12-28T00:00:00Z\\n\' "{data_vol}"; exit 0 ;; '
        '"volume inspect"*) echo "Error: No such volume" >&2; exit 1 ;; '
        '*"FROM pg_database WHERE datname"*) printf \'{"name":"governance","allow":true}\\n\'; exit 0 ;; '
        '*"pg_extension WHERE extname = \'age\'"*) echo f; exit 0 ;; '
        '*"pg_db_role_setting"*) echo f; exit 0 ;; '
        "esac\nexit 0\n"
    )
    docker_bin.chmod(0o755)

    # 1. Direct helper check: meta emits ONLY the PostgreSQL data volume and mounts match.
    helper_res = subprocess.run(
        [
            "bash",
            "-c",
            f"""
            set -u
            SCRIPT_DIR="{repo / 'scripts'}"
            _repo_root() {{ printf '%s' "{repo}"; }}
            _compose() {{ docker compose "$@"; }}
            eval "$(sed -n '
                /^_compose_postgres_meta()/,/^}}/p;
                /^_container_postgres_mounts_match_config()/,/^}}/p;
            ' "{repo / 'scripts' / 'unitares'}")"
            meta=$(_compose_postgres_meta)
            printf '%s\n' "$meta"
            _container_postgres_mounts_match_config
            """,
        ],
        env=env, capture_output=True, text=True, timeout=30,
    )
    assert helper_res.returncode == 0, helper_res.stderr
    assert f"volume={data_vol}" in helper_res.stdout
    assert cfg_vol not in helper_res.stdout
    assert backup_vol not in helper_res.stdout

    # 2. End-to-end `unitares start` succeeds without false mount mismatch.
    log.unlink(missing_ok=True)
    start_res = subprocess.run(
        [str(repo / "scripts" / "unitares"), "start"],
        env=env, capture_output=True, text=True, timeout=60,
    )
    assert start_res.returncode == 0, start_res.stderr
    assert "up -d --wait" in log.read_text()

    # 3. End-to-end `_migrate_quiesced` succeeds and swaps postgres-age cleanly.
    log.unlink(missing_ok=True)
    upd_res = subprocess.run(
        [
            "bash",
            "-c",
            f"""
            set -u
            SCRIPT_DIR="{repo / 'scripts'}"
            BACKUP_FILE=""
            MIGRATION_SCHEMA_BEFORE=""
            MIGRATION_SCHEMA_AFTER=""
            MIGRATION_APPLY_ATTEMPTED=0
            MIGRATION_AGE_SWAP_BLOCKED=0
            MIGRATION_AGE_EXTENSION_FOUND=0
            MIGRATION_PG_CONTAINER_EXISTED=0
            MIGRATION_RUNNING_BEFORE=""
            MIGRATION_RUNNING_BEFORE_OK=0
            _repo_root() {{ printf '%s' "{repo}"; }}
            _compose() {{ docker compose "$@"; }}
            _migration_db_url() {{ echo "postgresql://postgres:postgres@localhost/governance"; }}
            _env_value() {{ echo "$2"; }}
            _wait_for_postgres() {{ return 0; }}
            _db_schema_version() {{ echo "89"; }}
            _migrations() {{ echo "No pending migrations."; }}
            _backup_db() {{ BACKUP_FILE="/tmp/fake.sql"; return 0; }}
            eval "$(sed -n '
                /^_compose_postgres_meta()/,/^}}/p;
                /^_compose_has_age_preload()/,/^}}/p;
                /^_compose_project_name()/,/^}}/p;
                /^_postgres_volume_fingerprint()/,/^}}/p;
                /^_age_free_marker_path()/,/^}}/p;
                /^_is_age_free_marked()/,/^}}/p;
                /^_mark_age_free()/,/^}}/p;
                /^_clear_age_free_marker()/,/^}}/p;
                /^_has_existing_postgres_volume()/,/^}}/p;
                /^_guard_absent_postgres_volume()/,/^}}/p;
                /^_container_postgres_mounts_match_config()/,/^}}/p;
                /^_verify_existing_container_mounts_for_swap()/,/^}}/p;
                /^_db_has_age_extension()/,/^}}/p;
                /^_db_has_age_preload()/,/^}}/p;
                /^_migrate_quiesced()/,/^}}/p;
            ' "{repo / 'scripts' / 'unitares'}")"
            _migrate_quiesced v5.3.0
            """,
        ],
        env=env, capture_output=True, text=True, timeout=60,
    )
    assert upd_res.returncode == 0, upd_res.stderr
    assert "up -d --build --wait postgres-age" in log.read_text()


def test_custom_pgdata_volumes_binds_and_unidentifiable_mounts(tmp_path):
    """Custom PGDATA (dict or list environment) must resolve PostgreSQL storage
    mounts symmetrically, detect named volumes and non-empty bind mounts after
    `docker compose down`, fail closed on anonymous/unsupported PGDATA mounts,
    and allow matching containers with non-data volumes cleanly."""
    env, log = _fake_bin(tmp_path, launchd=False, compose=True, services="")
    repo, _ = _checkout_on_release(tmp_path)
    proj = repo.name.lower()
    cfg_file = tmp_path / "cfg.json"
    mounts_file = tmp_path / "mounts.json"

    # Case 1: Custom PGDATA=/pgdata + named volume at /pgdata after `compose down` -> blocked.
    vol_name = f"{proj}_custom-pgdata"
    cfg_file.write_text(json.dumps({
        "name": proj,
        "services": {
            "governance-mcp": {"environment": {}},
            "postgres-age": {
                "environment": {"PGDATA": "/pgdata"},
                "volumes": [
                    {"type": "volume", "source": "custom-pgdata", "target": "/pgdata"},
                    {"type": "volume", "source": "pg-config", "target": "/etc/postgresql"},
                ],
            }
        },
        "volumes": {
            "custom-pgdata": {"name": vol_name},
            "pg-config": {"name": f"{proj}_pg-config"},
        },
    }))
    docker_bin = tmp_path / "bin" / "docker"
    docker_bin.write_text(
        "#!/bin/sh\n"
        f"echo \"$*\" >> {log}\n"
        "[ \"$1 $2\" = \"compose version\" ] && exit 0\n"
        'case "$*" in '
        f'*"config --format json"*) cat "{cfg_file}"; exit 0 ;; '
        '*"ps -a --services"*) exit 0 ;; '
        '*"ps --status running --services"*) exit 0 ;; '
        f'"volume inspect"*{vol_name}*) printf \'%s|2026-12-28T00:00:00Z\\n\' "{vol_name}"; exit 0 ;; '
        '"volume inspect"*) echo "Error: No such volume" >&2; exit 1 ;; '
        "esac\nexit 0\n"
    )
    docker_bin.chmod(0o755)

    res1 = subprocess.run(
        [str(repo / "scripts" / "unitares"), "start"],
        env=env, capture_output=True, text=True, timeout=60,
    )
    assert res1.returncode == 1
    assert f"persistent postgres-age volume already exists ({vol_name})" in res1.stderr
    assert " up " not in log.read_text()

    # Case 2: List-form PGDATA=/pgdata + non-empty bind mount at /pgdata after `compose down` -> blocked.
    bind_dir = tmp_path / "srv_pgdata"
    bind_dir.mkdir()
    (bind_dir / "PG_VERSION").write_text("17\n")
    cfg_file.write_text(json.dumps({
        "name": proj,
        "services": {
            "governance-mcp": {"environment": {}},
            "postgres-age": {
                "environment": ["PGDATA=/pgdata"],
                "volumes": [
                    {"type": "bind", "source": str(bind_dir), "target": "/pgdata"},
                ],
            }
        },
    }))
    log.unlink(missing_ok=True)
    res2 = subprocess.run(
        [str(repo / "scripts" / "unitares"), "start"],
        env=env, capture_output=True, text=True, timeout=60,
    )
    assert res2.returncode == 1
    assert f"bind:{bind_dir.resolve()}" in res2.stderr
    assert " up " not in log.read_text()

    # Case 3: Anonymous / unsupported mount covering PGDATA -> fail closed (exit 1, no compose up).
    for bad_mount in (
        {"type": "volume", "target": "/pgdata"},
        {"type": "tmpfs", "target": "/pgdata"},
        "/pgdata",
    ):
        cfg_file.write_text(json.dumps({
            "name": proj,
            "services": {
                "governance-mcp": {"environment": {}},
                "postgres-age": {
                    "environment": {"PGDATA": "/pgdata"},
                    "volumes": [bad_mount],
                }
            },
        }))
        log.unlink(missing_ok=True)
        res3 = subprocess.run(
            [str(repo / "scripts" / "unitares"), "start"],
            env=env, capture_output=True, text=True, timeout=60,
        )
        assert res3.returncode == 1, f"expected fail-closed for {bad_mount!r}"
        assert "could not inspect Docker Compose configuration" in res3.stderr
        assert " up " not in log.read_text()

    # Case 4: Existing container with matching custom PGDATA mount + non-data volume -> succeeds.
    cfg_file.write_text(json.dumps({
        "name": proj,
        "services": {
            "governance-mcp": {"environment": {}},
            "postgres-age": {
                "environment": {"PGDATA": "/pgdata/18/docker"},
                "volumes": [
                    {"type": "volume", "source": "custom-pgdata", "target": "/pgdata"},
                    {"type": "volume", "source": "pg-config", "target": "/etc/postgresql"},
                ],
            }
        },
        "volumes": {
            "custom-pgdata": {"name": vol_name},
            "pg-config": {"name": f"{proj}_pg-config"},
        },
    }))
    mounts_file.write_text(json.dumps({
        "Mounts": [
            {"Type": "volume", "Name": vol_name, "Destination": "/pgdata"},
            {"Type": "volume", "Name": f"{proj}_pg-config", "Destination": "/etc/postgresql"},
        ],
        "Config": {"Env": ["PGDATA=/pgdata/18/docker"]},
    }))
    docker_bin.write_text(
        "#!/bin/sh\n"
        f"echo \"$*\" >> {log}\n"
        "[ \"$1 $2\" = \"compose version\" ] && exit 0\n"
        'case "$*" in '
        f'*"config --format json"*) cat "{cfg_file}"; exit 0 ;; '
        '*"ps -a --services"*) printf \'postgres-age\\ngovernance-mcp\\n\'; exit 0 ;; '
        '*"ps --status running --services"*) printf \'postgres-age\\n\'; exit 0 ;; '
        '*"ps -a -q postgres-age"*) printf \'cid-pg\\n\'; exit 0 ;; '
        f'"inspect --format"*Mounts*) cat "{mounts_file}"; exit 0 ;; '
        f'"volume inspect"*{vol_name}*) printf \'%s|2026-12-28T00:00:00Z\\n\' "{vol_name}"; exit 0 ;; '
        '"volume inspect"*) echo "Error: No such volume" >&2; exit 1 ;; '
        '*"FROM pg_database WHERE datname"*) printf \'{"name":"governance","allow":true}\\n\'; exit 0 ;; '
        '*"pg_extension WHERE extname = \'age\'"*) echo f; exit 0 ;; '
        '*"pg_db_role_setting"*) echo f; exit 0 ;; '
        "esac\nexit 0\n"
    )
    docker_bin.chmod(0o755)
    log.unlink(missing_ok=True)
    res4 = subprocess.run(
        [str(repo / "scripts" / "unitares"), "start"],
        env=env, capture_output=True, text=True, timeout=60,
    )
    assert res4.returncode == 0, res4.stderr
    assert "up -d --wait" in log.read_text()


def test_cluster_path_and_mount_destination_mismatch_blocks_and_invalidates_stamp(tmp_path):
    """Changing PGDATA within the same mounted volume or changing mount
    destination must fail _container_postgres_mounts_match_config(), refuse to
    stamp or recreate postgres-age, and invalidate any prior no-AGE stamp —
    while a stock PG18 upgrade with matching PGDATA + destination succeeds."""
    env, log = _fake_bin(tmp_path, launchd=False, compose=True, services="postgres-age\ngovernance-mcp")
    repo, _ = _checkout_on_release(tmp_path)
    proj = repo.name.lower()
    vol_name = f"{proj}_postgres-age-data"
    cfg_file = tmp_path / "cfg.json"
    inspect_file = tmp_path / "inspect.json"
    container_state = tmp_path / "container_present"
    container_state.write_text("1")
    marker = tmp_path / "state" / "no-age-verified" / f"{proj}.stamp"

    docker_bin = tmp_path / "bin" / "docker"
    docker_bin.write_text(
        "#!/bin/sh\n"
        f"echo \"$*\" >> {log}\n"
        "[ \"$1 $2\" = \"compose version\" ] && exit 0\n"
        'case "$*" in '
        f'*"config --format json"*) cat "{cfg_file}"; exit 0 ;; '
        f'*"ps -a --services"*) if [ -f "{container_state}" ]; then printf \'postgres-age\\ngovernance-mcp\\n\'; fi; exit 0 ;; '
        f'*"ps --status running --services"*) if [ -f "{container_state}" ]; then printf \'postgres-age\\n\'; fi; exit 0 ;; '
        f'*"ps -a -q postgres-age"*) if [ -f "{container_state}" ]; then printf \'cid-pg\\n\'; fi; exit 0 ;; '
        f'"inspect --format"*Mounts*) cat "{inspect_file}"; exit 0 ;; '
        f'"volume inspect"*{vol_name}*) printf \'%s|2026-12-28T00:00:00Z\\n\' "{vol_name}"; exit 0 ;; '
        '"volume inspect"*) echo "Error: No such volume" >&2; exit 1 ;; '
        '*"FROM pg_database WHERE datname"*) printf \'{"name":"governance","allow":true}\\n\'; exit 0 ;; '
        '*"pg_extension WHERE extname = \'age\'"*) echo f; exit 0 ;; '
        '*"pg_db_role_setting"*) echo f; exit 0 ;; '
        "esac\nexit 0\n"
    )
    docker_bin.chmod(0o755)
    env.pop("UNITARES_AGE_VOLUME_VERIFIED", None)

    # 1. Container runs PGDATA=/var/lib/postgresql/18/docker on postgres-age-data:/var/lib/postgresql,
    #    Compose override changes PGDATA=/var/lib/postgresql/other on the SAME volume -> mismatch & no stamp!
    inspect_file.write_text(json.dumps({
        "Mounts": [{"Type": "volume", "Name": vol_name, "Destination": "/var/lib/postgresql"}],
        "Config": {
            "Env": ["PGDATA=/var/lib/postgresql/18/docker"],
            "Cmd": ["postgres", "-c", "shared_preload_libraries=age"],
        },
    }))
    cfg_file.write_text(json.dumps({
        "name": proj,
        "services": {
            "governance-mcp": {"environment": {}},
            "postgres-age": {
                "environment": {"PGDATA": "/var/lib/postgresql/other"},
                "volumes": [
                    {"type": "volume", "source": "postgres-age-data", "target": "/var/lib/postgresql"}
                ],
            }
        },
        "volumes": {"postgres-age-data": {"name": vol_name}},
    }))
    log.unlink(missing_ok=True)
    res_pgdata = subprocess.run(
        [str(repo / "scripts" / "unitares"), "start"],
        env=env, capture_output=True, text=True, timeout=60,
    )
    assert res_pgdata.returncode == 1
    assert "differ from the existing container's actual mount" in res_pgdata.stderr
    assert " up " not in log.read_text()
    assert not marker.exists()

    # 2. Container mounts postgres-age-data at /var/lib/postgresql/data,
    #    Compose override changes destination to /var/lib/postgresql -> mismatch & no stamp!
    inspect_file.write_text(json.dumps({
        "Mounts": [{"Type": "volume", "Name": vol_name, "Destination": "/var/lib/postgresql/data"}],
        "Config": {"Env": ["PGDATA=/var/lib/postgresql/18/docker"]},
    }))
    cfg_file.write_text(json.dumps({
        "name": proj,
        "services": {
            "governance-mcp": {"environment": {}},
            "postgres-age": {
                "volumes": [
                    {"type": "volume", "source": "postgres-age-data", "target": "/var/lib/postgresql"}
                ],
            }
        },
        "volumes": {"postgres-age-data": {"name": vol_name}},
    }))
    log.unlink(missing_ok=True)
    res_dest = subprocess.run(
        [str(repo / "scripts" / "unitares"), "start"],
        env=env, capture_output=True, text=True, timeout=60,
    )
    assert res_dest.returncode == 1
    assert "differ from the existing container's actual mount" in res_dest.stderr
    assert " up " not in log.read_text()
    assert not marker.exists()

    # 3. Stock PG18 upgrade (both /var/lib/postgresql/18/docker on /var/lib/postgresql) -> matches & stamps!
    inspect_file.write_text(json.dumps({
        "Mounts": [{"Type": "volume", "Name": vol_name, "Destination": "/var/lib/postgresql"}],
        "Config": {
            "Env": ["PGDATA=/var/lib/postgresql/18/docker"],
            "Cmd": ["postgres", "-c", "shared_preload_libraries=age"],
        },
    }))
    log.unlink(missing_ok=True)
    res_stock = subprocess.run(
        [str(repo / "scripts" / "unitares"), "start"],
        env=env, capture_output=True, text=True, timeout=60,
    )
    assert res_stock.returncode == 0, res_stock.stderr
    assert "up -d --wait" in log.read_text()
    assert marker.exists()
    assert "pgdata=/var/lib/postgresql/18/docker" in marker.read_text()

    # 4. After `docker compose down`, changing PGDATA to /var/lib/postgresql/other invalidates the stamp!
    container_state.unlink()
    cfg_file.write_text(json.dumps({
        "name": proj,
        "services": {
            "governance-mcp": {"environment": {}},
            "postgres-age": {
                "environment": {"PGDATA": "/var/lib/postgresql/other"},
                "volumes": [
                    {"type": "volume", "source": "postgres-age-data", "target": "/var/lib/postgresql"}
                ],
            }
        },
        "volumes": {"postgres-age-data": {"name": vol_name}},
    }))
    log.unlink(missing_ok=True)
    res_invalid = subprocess.run(
        [str(repo / "scripts" / "unitares"), "start"],
        env=env, capture_output=True, text=True, timeout=60,
    )
    assert res_invalid.returncode == 1
    assert f"persistent postgres-age volume already exists ({vol_name})" in res_invalid.stderr
    assert " up " not in log.read_text()


def test_cluster_wide_age_extension_probe_checks_every_database_and_fails_closed(tmp_path):
    """_db_has_age_extension() must inspect every non-template0 database in the
    Compose PostgreSQL cluster:
    1. governance='f' while another DB ('analytics')='t' -> returns 't' and
       blocks both `unitares start` and `_migrate_quiesced` (naming `analytics`
       in the DROP EXTENSION command).
    2. Any non-template0 DB with datallowconn=false -> fails closed (rc != 0)
       and blocks container swap.
    3. Query failure on a second DB -> fails closed (rc != 0) and blocks swap.
    4. Special characters in DB name safely rewrite only the URI path without
       corrupting credentials or host."""
    env, log = _fake_bin(tmp_path, launchd=False, compose=True, services="postgres-age\ngovernance-mcp")
    repo, _ = _checkout_on_release(tmp_path)
    proj = repo.name.lower()
    vol_name = f"{proj}_postgres-age-data"
    cfg_file = tmp_path / "cfg.json"
    cfg_file.write_text(json.dumps({
        "name": proj,
        "services": {
            "governance-mcp": {"environment": {}},
            "postgres-age": {
                "volumes": [
                    {"type": "volume", "source": "postgres-age-data", "target": "/var/lib/postgresql"}
                ],
            }
        },
        "volumes": {"postgres-age-data": {"name": vol_name}},
    }))
    inspect_file = tmp_path / "inspect.json"
    inspect_file.write_text(json.dumps({
        "Mounts": [{"Type": "volume", "Name": vol_name, "Destination": "/var/lib/postgresql"}],
        "Config": {"Env": ["PGDATA=/var/lib/postgresql/18/docker"]},
    }))
    db_list_file = tmp_path / "db_list.jsonl"
    mode_file = tmp_path / "probe_mode.txt"

    docker_bin = tmp_path / "bin" / "docker"
    docker_bin.write_text(
        "#!/bin/sh\n"
        f"echo \"$*\" >> {log}\n"
        "[ \"$1 $2\" = \"compose version\" ] && exit 0\n"
        'case "$*" in '
        f'*"config --format json"*) cat "{cfg_file}"; exit 0 ;; '
        '*"ps -a --services"*) printf \'postgres-age\\ngovernance-mcp\\n\'; exit 0 ;; '
        '*"ps --status running --services"*) printf \'postgres-age\\n\'; exit 0 ;; '
        '*"ps -a -q postgres-age"*) printf \'cid-pg\\n\'; exit 0 ;; '
        f'"inspect --format"*Mounts*) cat "{inspect_file}"; exit 0 ;; '
        f'"volume inspect"*{vol_name}*) printf \'%s|2026-12-28T00:00:00Z\\n\' "{vol_name}"; exit 0 ;; '
        f'*"FROM pg_database WHERE datname"*) cat "{db_list_file}"; exit 0 ;; '
        '*"pg_extension WHERE extname = \'age\'"*) '
        f'  mode=$(cat "{mode_file}")\n'
        '  case "$mode:$*" in '
        '    second_has_age:*/analytics*) echo t; exit 0 ;; '
        '    second_has_age:*) echo f; exit 0 ;; '
        '    both_have_age:*/analytics*) echo t; exit 0 ;; '
        '    both_have_age:*/governance*) echo t; exit 0 ;; '
        '    both_have_age:*) echo f; exit 0 ;; '
        '    second_fails:*/analytics*) exit 2 ;; '
        '    second_fails:*) echo f; exit 0 ;; '
        '    all_clean:*) echo f; exit 0 ;; '
        '  esac; exit 1 ;; '
        '*"pg_db_role_setting"*) echo f; exit 0 ;; '
        "esac\nexit 0\n"
    )
    docker_bin.chmod(0o755)

    # Case 1: governance='f', analytics='t' -> blocks `unitares start` AND `_migrate_quiesced` names `analytics`.
    db_list_file.write_text(
        '{"name":"analytics","allow":true}\n'
        '{"name":"governance","allow":true}\n'
        '{"name":"postgres","allow":true}\n'
    )
    mode_file.write_text("second_has_age")
    log.unlink(missing_ok=True)
    res_start = subprocess.run(
        [str(repo / "scripts" / "unitares"), "start"],
        env=env, capture_output=True, text=True, timeout=60,
    )
    assert res_start.returncode == 1
    assert "Apache AGE is still installed in pg_extension" in res_start.stderr
    assert " up " not in log.read_text()

    log.unlink(missing_ok=True)
    res_upd = subprocess.run(
        [
            "bash",
            "-c",
            f"""
            set -u
            SCRIPT_DIR="{repo / 'scripts'}"
            BACKUP_FILE=""
            MIGRATION_SCHEMA_BEFORE=""
            MIGRATION_SCHEMA_AFTER=""
            MIGRATION_APPLY_ATTEMPTED=0
            MIGRATION_AGE_SWAP_BLOCKED=0
            MIGRATION_AGE_EXTENSION_FOUND=0
            MIGRATION_PG_CONTAINER_EXISTED=0
            MIGRATION_RUNNING_BEFORE=""
            MIGRATION_RUNNING_BEFORE_OK=0
            _repo_root() {{ printf '%s' "{repo}"; }}
            _compose() {{ docker compose "$@"; }}
            _migration_db_url() {{ echo "postgresql://postgres:p%40ss%2Fw@localhost:5432/governance"; }}
            _env_value() {{ echo "$2"; }}
            _wait_for_postgres() {{ return 0; }}
            _db_schema_version() {{ echo "89"; }}
            _migrations() {{ echo "No pending migrations."; }}
            _backup_db() {{ BACKUP_FILE="/tmp/fake.sql"; return 0; }}
            eval "$(sed -n '
                /^_compose_postgres_meta()/,/^}}/p;
                /^_compose_has_age_preload()/,/^}}/p;
                /^_compose_project_name()/,/^}}/p;
                /^_postgres_volume_fingerprint()/,/^}}/p;
                /^_age_free_marker_path()/,/^}}/p;
                /^_is_age_free_marked()/,/^}}/p;
                /^_mark_age_free()/,/^}}/p;
                /^_clear_age_free_marker()/,/^}}/p;
                /^_has_existing_postgres_volume()/,/^}}/p;
                /^_guard_absent_postgres_volume()/,/^}}/p;
                /^_container_postgres_mounts_match_config()/,/^}}/p;
                /^_verify_existing_container_mounts_for_swap()/,/^}}/p;
                /^_db_has_age_extension()/,/^}}/p;
                /^_db_has_age_preload()/,/^}}/p;
                /^_migrate_quiesced()/,/^}}/p;
            ' "{repo / 'scripts' / 'unitares'}")"
            _migrate_quiesced v5.3.0
            """,
        ],
        env=env, capture_output=True, text=True, timeout=60,
    )
    assert res_upd.returncode == 1
    assert "non-UNITARES database(s) sharing this postgres-age container: analytics" in res_upd.stderr
    assert "do NOT back up or migrate non-UNITARES databases" in res_upd.stderr
    assert "pg_dump -U postgres -Fc -d analytics > analytics.dump" in res_upd.stderr
    assert "DROP EXTENSION IF EXISTS age CASCADE;" not in res_upd.stderr
    assert " up " not in log.read_text()
    # Password percent-encoding was preserved when rewriting URI path for analytics.
    assert "postgresql://postgres:p%40ss%2Fw@localhost:5432/analytics" in log.read_text()

    # Case 1b: BOTH governance AND analytics have AGE -> DROP EXTENSION printed
    # ONLY for governance, while analytics gets the separate non-UNITARES warning.
    mode_file.write_text("both_have_age")
    log.unlink(missing_ok=True)
    res_both = subprocess.run(
        [
            "bash",
            "-c",
            f"""
            set -u
            SCRIPT_DIR="{repo / 'scripts'}"
            BACKUP_FILE=""
            MIGRATION_SCHEMA_BEFORE=""
            MIGRATION_SCHEMA_AFTER=""
            MIGRATION_APPLY_ATTEMPTED=0
            MIGRATION_AGE_SWAP_BLOCKED=0
            MIGRATION_AGE_EXTENSION_FOUND=0
            MIGRATION_PG_CONTAINER_EXISTED=0
            MIGRATION_RUNNING_BEFORE=""
            MIGRATION_RUNNING_BEFORE_OK=0
            _repo_root() {{ printf '%s' "{repo}"; }}
            _compose() {{ docker compose "$@"; }}
            _migration_db_url() {{ echo "postgresql://postgres:p%40ss%2Fw@localhost:5432/governance"; }}
            _env_value() {{ echo "$2"; }}
            _wait_for_postgres() {{ return 0; }}
            _db_schema_version() {{ echo "89"; }}
            _migrations() {{ echo "No pending migrations."; }}
            _backup_db() {{ BACKUP_FILE="/tmp/fake.sql"; return 0; }}
            eval "$(sed -n '
                /^_compose_postgres_meta()/,/^}}/p;
                /^_compose_has_age_preload()/,/^}}/p;
                /^_compose_project_name()/,/^}}/p;
                /^_postgres_volume_fingerprint()/,/^}}/p;
                /^_age_free_marker_path()/,/^}}/p;
                /^_is_age_free_marked()/,/^}}/p;
                /^_mark_age_free()/,/^}}/p;
                /^_clear_age_free_marker()/,/^}}/p;
                /^_has_existing_postgres_volume()/,/^}}/p;
                /^_guard_absent_postgres_volume()/,/^}}/p;
                /^_container_postgres_mounts_match_config()/,/^}}/p;
                /^_verify_existing_container_mounts_for_swap()/,/^}}/p;
                /^_db_has_age_extension()/,/^}}/p;
                /^_db_has_age_preload()/,/^}}/p;
                /^_migrate_quiesced()/,/^}}/p;
            ' "{repo / 'scripts' / 'unitares'}")"
            _migrate_quiesced v5.3.0
            """,
        ],
        env=env, capture_output=True, text=True, timeout=60,
    )
    assert res_both.returncode == 1
    assert 'psql -U postgres -d governance -c "DROP EXTENSION IF EXISTS age CASCADE;"' in res_both.stderr
    assert 'psql -U postgres -d analytics -c "DROP EXTENSION IF EXISTS age CASCADE;"' not in res_both.stderr
    assert "non-UNITARES database(s) sharing this postgres-age container: analytics" in res_both.stderr
    assert "pg_dump -U postgres -Fc -d analytics > analytics.dump" in res_both.stderr
    assert " up " not in log.read_text()

    # Case 2: Non-template0 DB with datallowconn=false -> fails closed before swap.
    db_list_file.write_text(
        '{"name":"governance","allow":true}\n'
        '{"name":"locked_db","allow":false}\n'
    )
    mode_file.write_text("all_clean")
    log.unlink(missing_ok=True)
    res_locked = subprocess.run(
        [str(repo / "scripts" / "unitares"), "start"],
        env=env, capture_output=True, text=True, timeout=60,
    )
    assert res_locked.returncode == 1
    assert "could not verify whether Apache AGE is still installed" in res_locked.stderr
    assert " up " not in log.read_text()

    # Case 3: Query failure on a second DB -> fails closed before swap.
    db_list_file.write_text(
        '{"name":"analytics","allow":true}\n'
        '{"name":"governance","allow":true}\n'
    )
    mode_file.write_text("second_fails")
    log.unlink(missing_ok=True)
    res_fail = subprocess.run(
        [str(repo / "scripts" / "unitares"), "start"],
        env=env, capture_output=True, text=True, timeout=60,
    )
    assert res_fail.returncode == 1
    assert "could not verify whether Apache AGE is still installed" in res_fail.stderr
    assert " up " not in log.read_text()

    # Case 4: Special chars in DB name (space + slash) safely rewritten & verified clean -> succeeds.
    db_list_file.write_text(
        '{"name":"governance","allow":true}\n'
        '{"name":"my db/1","allow":true}\n'
    )
    mode_file.write_text("all_clean")
    log.unlink(missing_ok=True)
    res_special = subprocess.run(
        [str(repo / "scripts" / "unitares"), "start"],
        env=env, capture_output=True, text=True, timeout=60,
    )
    assert res_special.returncode == 0, res_special.stderr
    assert "/my%20db%2F1" in log.read_text()
    assert "up -d --wait" in log.read_text()


def test_rollback_code_refuses_age_dependent_release_once_age_removed(tmp_path):
    """Once Apache AGE is removed (or already swapped out), _rollback_code must
    refuse automatic rollback to an AGE-dependent release (v1.0.0 with
    FROM apache/age or REQUIRED_EXTENSIONS=('age', ...)), keep v2.0.0 checked
    out, and stop writers — while still allowing rollback if the database was
    never swapped and AGE is still installed in the UNITARES database."""
    repo = tmp_path / "repo"
    repo.mkdir()
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-C", str(repo)]
    subprocess.run([*git, "init", "-q"], check=True)
    (repo / "db" / "postgres").mkdir(parents=True)
    (repo / "src" / "db").mkdir(parents=True)
    (repo / "db" / "postgres" / "Dockerfile.age-vector").write_text(
        "FROM apache/age:release_PG18_1.7.0\n"
    )
    (repo / "src" / "db" / "postgres_backend.py").write_text(
        'REQUIRED_EXTENSIONS = ("age", "vector", "pgcrypto", "pg_trgm")\n'
    )
    subprocess.run([*git, "add", "."], check=True)
    subprocess.run([*git, "commit", "-q", "-m", "v1.0.0"], check=True)
    subprocess.run([*git, "tag", "-a", "v1.0.0", "-m", "v1.0.0"], check=True)
    v1_sha = subprocess.run([*git, "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()

    # v2.0.0 retires Apache AGE.
    (repo / "db" / "postgres" / "Dockerfile.age-vector").write_text(
        "FROM postgres:18\n"
    )
    (repo / "src" / "db" / "postgres_backend.py").write_text(
        'REQUIRED_EXTENSIONS = ("pgcrypto", "pg_trgm")\n'
    )
    subprocess.run([*git, "add", "."], check=True)
    subprocess.run([*git, "commit", "-q", "-m", "v2.0.0"], check=True)
    subprocess.run([*git, "tag", "-a", "v2.0.0", "-m", "v2.0.0"], check=True)
    v2_sha = subprocess.run([*git, "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()

    def _run_rollback(*, swap_blocked: int, pg_existed: int, age_present: str):
        events = tmp_path / f"events_{swap_blocked}_{pg_existed}_{age_present}.log"
        events.unlink(missing_ok=True)
        subprocess.run([*git, "checkout", "-q", "--detach", v2_sha], check=True)
        script = f'''
eval "$(sed -n '
    /^_env_value()/,/^}}/p;
    /^_db_has_age_extension()/,/^}}/p;
    /^_dialectic_frontier_advanced()/,/^}}/p;
    /^_backup_hint()/,/^}}/p;
    /^_rollback_code()/,/^}}/p;
' "{CLI}")"
_repo_root() {{ printf '%s' "{repo}"; }}
_migration_db_url() {{ echo "postgresql://postgres:postgres@localhost:5432/governance"; }}
_compose() {{
    printf 'compose %s\\n' "$*" >> "{events}"
    case "$*" in
        *"FROM pg_database WHERE datname"*) printf '{{"name":"governance","allow":true}}\\n'; return 0 ;;
        *"pg_extension WHERE extname = 'age'"*) echo {age_present}; return 0 ;;
    esac
    return 0
}}
MIGRATION_SCHEMA_BEFORE=89
MIGRATION_SCHEMA_AFTER=89
MIGRATION_APPLY_ATTEMPTED=0
MIGRATION_AGE_EXTENSION_FOUND=0
MIGRATION_AGE_SWAP_BLOCKED={swap_blocked}
MIGRATION_PG_CONTAINER_EXISTED={pg_existed}
BACKUP_FILE=""
_rollback_code "{repo}" v1.0.0 "{v1_sha}" v2.0.0
'''
        res = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=30)
        head = subprocess.run([*git, "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()
        trace = events.read_text().splitlines() if events.exists() else []
        return res, head, trace

    # Case A: AGE already swapped out (MIGRATION_AGE_SWAP_BLOCKED=0), e.g., post-swap `compose up` failed -> REFUSE rollback!
    res_a, head_a, trace_a = _run_rollback(swap_blocked=0, pg_existed=1, age_present="f")
    assert res_a.returncode == 1
    assert "REFUSING automatic code rollback: v1.0.0 requires Apache AGE" in res_a.stderr
    assert "Repair forward on v2.0.0" in res_a.stderr
    assert head_a == v2_sha
    assert "compose stop governance-mcp lease-plane" in trace_a
    assert not any("compose up " in line for line in trace_a)

    # Case B: Early failure (MIGRATION_AGE_SWAP_BLOCKED=1), but operator already dropped AGE (age_present='f') -> REFUSE rollback!
    res_b, head_b, trace_b = _run_rollback(swap_blocked=1, pg_existed=1, age_present="f")
    assert res_b.returncode == 1
    assert "REFUSING automatic code rollback: v1.0.0 requires Apache AGE" in res_b.stderr
    assert head_b == v2_sha
    assert not any("compose up " in line for line in trace_b)

    # Case C: Early failure BEFORE AGE was dropped (MIGRATION_AGE_SWAP_BLOCKED=1, age_present='t') -> safe rollback to v1.0.0!
    res_c, head_c, trace_c = _run_rollback(swap_blocked=1, pg_existed=1, age_present="t")
    assert "Rolling the code back to v1.0.0" in res_c.stderr
    assert head_c == v1_sha
    assert "compose up -d --build --wait" in trace_c


def test_apply_zero_without_redis_fails_closed_and_local_redis_url_attaches_profile(tmp_path):
    """Grok [P1] #2 + [P2] #6 (74dd1f73c):
    1. UNITARES_SESSION_MIRROR_APPLY=0 WITHOUT Redis configured (empty REDIS_URL
       and REDIS_SENTINEL_HOSTS) MUST fail closed in both cmd_start and
       _migrate_legacy_redis_state rather than starting degraded-local.
    2. REDIS_URL=redis://redis:6379/0 (even with COMPOSE_PROFILES unset)
       automatically passes `--profile redis` in cmd_start and
       _build_and_start_updated_stack so the Compose redis container starts.
    3. External REDIS_URL=redis://external-redis:6379/0 does NOT pass
       `--profile redis`."""
    repo = tmp_path / "repo"
    (repo / "scripts" / "migration").mkdir(parents=True)
    (repo / "scripts" / "migration" / "migrate_redis_to_postgres.py").write_text("# stub\n")
    (repo / ".env").write_text("POSTGRES_DB=governance\nCOMPOSE_PROJECT_NAME=unitares_r48\n")

    apply0_no_redis_cfg = json.dumps(
        {
            "services": {
                "governance-mcp": {
                    "environment": {
                        "REDIS_URL": "",
                        "REDIS_ENABLED": "",
                        "REDIS_SENTINEL_HOSTS": "",
                        "UNITARES_SESSION_MIRROR_APPLY": "0",
                    }
                }
            }
        },
        separators=(",", ":"),
    )
    local_redis_cfg = json.dumps(
        {
            "services": {
                "governance-mcp": {
                    "environment": {
                        "REDIS_URL": "redis://redis:6379/0",
                        "REDIS_ENABLED": "",
                        "REDIS_SENTINEL_HOSTS": "",
                        "UNITARES_SESSION_MIRROR_APPLY": "0",
                    }
                }
            }
        },
        separators=(",", ":"),
    )
    external_redis_cfg = json.dumps(
        {
            "services": {
                "governance-mcp": {
                    "environment": {
                        "REDIS_URL": "redis://external-redis:6379/0",
                        "REDIS_ENABLED": "",
                        "REDIS_SENTINEL_HOSTS": "",
                        "UNITARES_SESSION_MIRROR_APPLY": "0",
                    }
                }
            }
        },
        separators=(",", ":"),
    )
    empty_vol_cfg = json.dumps(
        {"name": "unitares_r48", "services": {"redis": {}}, "volumes": {}},
        separators=(",", ":"),
    )
    cmd_start_sed = f"/^cmd_start()/,/^}}/p;{_REDIS_HELPER_SED}"

    state_dir = tmp_path / "state"
    log_bad = tmp_path / "bad.log"
    log_local = tmp_path / "local.log"
    log_ext = tmp_path / "ext.log"

    script = f'''
export UNITARES_STATE_DIR="{state_dir}"
unset REDIS_URL REDIS_ENABLED REDIS_SENTINEL_HOSTS COMPOSE_PROFILES UNITARES_SESSION_MIRROR_APPLY
eval "$(sed -n '{cmd_start_sed}' "{CLI}")"
_repo_root() {{ echo "{repo}"; }}
_has_homebrew_option() {{ return 1; }}
_is_homebrew_package() {{ return 1; }}
_require_compose_install() {{ return 0; }}
_guard_postgres_age_before_up() {{ return 0; }}
_db_has_age_extension() {{ echo "f"; }}
_db_has_age_preload() {{ echo "f"; }}
_container_postgres_mounts_match_config() {{ return 0; }}
_mark_age_free() {{ :; }}
_clear_age_free_marker() {{ :; }}

# 1. APPLY=0 without Redis configured -> fails closed in cmd_start & _migrate_legacy_redis_state!
CUR_CFG='{apply0_no_redis_cfg}'
CUR_LOG="{log_bad}"
_compose() {{
    printf '%s\\n' "$*" >> "$CUR_LOG"
    case "$*" in
        "config --format json") printf '%s\\n' "$CUR_CFG"; return 0 ;;
        "--profile redis config --format json") printf '%s\\n' '{empty_vol_cfg}'; return 0 ;;
        "--profile redis ps -a --services") printf 'redis\\n'; return 0 ;;
    esac
    return 0
}}
cmd_start 2>"{tmp_path}/r48_start_err.txt"
echo "START_BAD_RC=$?"
_migrate_legacy_redis_state 2>"{tmp_path}/r48_mig_err.txt"
echo "MIG_BAD_RC=$?"

# 2. APPLY=0 + REDIS_URL=redis://redis:6379/0 (COMPOSE_PROFILES unset) -> passes --profile redis!
CUR_CFG='{local_redis_cfg}'
CUR_LOG="{log_local}"
cmd_start
echo "START_LOCAL_RC=$?"
_build_and_start_updated_stack
echo "BUILD_LOCAL_RC=$?"

# 3. APPLY=0 + external REDIS_URL -> does NOT pass --profile redis!
CUR_CFG='{external_redis_cfg}'
CUR_LOG="{log_ext}"
cmd_start
echo "START_EXT_RC=$?"
_build_and_start_updated_stack
echo "BUILD_EXT_RC=$?"
'''
    res = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=30)
    assert res.returncode == 0, res.stderr
    assert "START_BAD_RC=1" in res.stdout
    assert "MIG_BAD_RC=1" in res.stdout
    assert "START_LOCAL_RC=0" in res.stdout
    assert "BUILD_LOCAL_RC=0" in res.stdout
    assert "START_EXT_RC=0" in res.stdout
    assert "BUILD_EXT_RC=0" in res.stdout

    # No compose up when APPLY=0 lacks Redis, and clear error messages emitted.
    bad_calls = log_bad.read_text(encoding="utf-8")
    assert "up -d" not in bad_calls
    assert "requires Redis to be configured" in (tmp_path / "r48_start_err.txt").read_text(encoding="utf-8")
    assert "requires Redis to be configured" in (tmp_path / "r48_mig_err.txt").read_text(encoding="utf-8")

    # Local Compose redis URL passes --profile redis on both start and update.
    local_lines = log_local.read_text(encoding="utf-8").splitlines()
    assert "--profile redis up -d --wait" in local_lines
    assert "--profile redis up -d --build --wait" in local_lines

    # External Redis URL skips --profile redis.
    ext_lines = log_ext.read_text(encoding="utf-8").splitlines()
    assert "up -d --wait" in ext_lines
    assert "up -d --build --wait" in ext_lines
    assert not any(line.startswith("--profile redis up ") for line in ext_lines)

    # 4. Codex [P1] (1a2e6661c): when _db_clear_pg_primary_reconciled fails under
    #    APPLY=0 + Redis, BOTH cmd_start and _migrate_legacy_redis_state MUST fail
    #    closed BEFORE starting governance-mcp writers!
    log_clear_fail = tmp_path / "clear_fail.log"
    clear_fail_script = f'''
export UNITARES_STATE_DIR="{state_dir}"
unset REDIS_URL REDIS_ENABLED REDIS_SENTINEL_HOSTS COMPOSE_PROFILES UNITARES_SESSION_MIRROR_APPLY
eval "$(sed -n '{cmd_start_sed}' "{CLI}")"
_repo_root() {{ echo "{repo}"; }}
_has_homebrew_option() {{ return 1; }}
_is_homebrew_package() {{ return 1; }}
_require_compose_install() {{ return 0; }}
_guard_postgres_age_before_up() {{ return 0; }}
_db_has_age_extension() {{ echo "f"; }}
_db_has_age_preload() {{ echo "f"; }}
_container_postgres_mounts_match_config() {{ return 0; }}
_mark_age_free() {{ :; }}
_clear_age_free_marker() {{ :; }}
_compose() {{
    printf '%s\\n' "$*" >> "{log_clear_fail}"
    case "$*" in
        "config --format json") printf '%s\\n' '{local_redis_cfg}'; return 0 ;;
        "--profile redis config --format json") printf '%s\\n' '{empty_vol_cfg}'; return 0 ;;
        "--profile redis ps -a --services") printf 'redis\\n'; return 0 ;;
        "up -d --wait postgres-age") return 0 ;;
        "exec -T postgres-age psql "*"DELETE FROM core.runtime_state"*) return 1 ;;
    esac
    return 0
}}
cmd_start 2>"{tmp_path}/clear_fail_start.err"
echo "CLEAR_FAIL_START_RC=$?"
_migrate_legacy_redis_state 2>"{tmp_path}/clear_fail_mig.err"
echo "CLEAR_FAIL_MIG_RC=$?"
'''
    cf = subprocess.run(["bash", "-c", clear_fail_script], capture_output=True, text=True, timeout=30)
    assert cf.returncode == 0, cf.stderr
    assert "CLEAR_FAIL_START_RC=1" in cf.stdout
    assert "CLEAR_FAIL_MIG_RC=1" in cf.stdout
    assert "could not clear PostgreSQL core.runtime_state" in (tmp_path / "clear_fail_start.err").read_text(encoding="utf-8")
    assert "could not clear PostgreSQL core.runtime_state" in (tmp_path / "clear_fail_mig.err").read_text(encoding="utf-8")
    cf_lines = log_clear_fail.read_text(encoding="utf-8").splitlines()
    assert "--profile redis up -d --wait" not in cf_lines
    assert "up -d --wait" not in cf_lines
