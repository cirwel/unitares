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
        f'. "{CLI}" help >/dev/null || exit $?\n'
        f"cat | {parser_name}"
    )
    run_env = os.environ.copy()
    run_env["UNITARES_SESSION_FILE"] = "/dev/null"
    return subprocess.run(
        ["bash", "-c", script],
        input=json.dumps(body),
        env=run_env,
        capture_output=True,
        text=True,
        timeout=10,
    )


def _source_cli_and_run(
    script: str,
    env: dict[str, str] | None = None,
    *,
    cli_path: Path = CLI,
    args: tuple[str, ...] | list[str] = (),
    check: bool = False,
    timeout: int = 30,
):
    """Source scripts/unitares, override shell functions, and run a snippet."""
    if env is None:
        run_env = os.environ.copy()
        run_env["UNITARES_SESSION_FILE"] = "/dev/null"
    else:
        run_env = env.copy()
        if (
            "UNITARES_SESSION_FILE" not in env
            or env.get("UNITARES_SESSION_FILE") == os.environ.get("UNITARES_SESSION_FILE")
        ):
            run_env["UNITARES_SESSION_FILE"] = "/dev/null"
    wrapped = f'. "{cli_path}" help >/dev/null || exit $?\n{script}'
    cmd = ["bash", "-c", wrapped]
    if args:
        cmd.extend(["bash", *args])
    return subprocess.run(
        cmd,
        env=run_env,
        capture_output=True,
        text=True,
        check=check,
        timeout=timeout,
    )


def _run_migration_snippet(
    tmp_path: Path,
    script: str,
    *,
    cli_path: Path = CLI,
    env: dict[str, str] | None = None,
    repo_root: Path | None = None,
    db_url: str = "postgresql://postgres:postgres@localhost:5432/governance",
    timeout: int = 30,
):
    """Source scripts/unitares with isolated migration state defaults and run a snippet."""
    root = repo_root if repo_root is not None else tmp_path
    if (
        env is not None
        and "UNITARES_STATE_DIR" in env
        and env["UNITARES_STATE_DIR"] != os.environ.get("UNITARES_STATE_DIR")
    ):
        state_dir = env["UNITARES_STATE_DIR"]
        run_env = env.copy()
    else:
        state_dir = str(tmp_path / "state")
        run_env = os.environ.copy() if env is None else env.copy()
        run_env.pop("UNITARES_STATE_DIR", None)
    prelude = (
        f'export UNITARES_STATE_DIR="{state_dir}"\n'
        'BACKUP_FILE=""\n'
        'MIGRATION_SCHEMA_BEFORE=""\n'
        'MIGRATION_SCHEMA_AFTER=""\n'
        "MIGRATION_APPLY_ATTEMPTED=0\n"
        "MIGRATION_AGE_SWAP_BLOCKED=0\n"
        "MIGRATION_AGE_EXTENSION_FOUND=0\n"
        "MIGRATION_PG_CONTAINER_EXISTED=0\n"
        'MIGRATION_RUNNING_BEFORE=""\n'
        "MIGRATION_RUNNING_BEFORE_OK=0\n"
        f'_repo_root() {{ printf \'%s\' "{root}"; }}\n'
        f'_migration_db_url() {{ printf \'%s\\n\' "{db_url}"; }}'
    )
    return _source_cli_and_run(
        f"{prelude}\n{script}",
        env=run_env,
        cli_path=cli_path,
        timeout=timeout,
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
        '  printf \'{"name":"%s","services":{"postgres-age":{"volumes":[{"type":"volume","source":"postgres-age-data","target":"/var/lib/postgresql"}]}},"volumes":{"postgres-age-data":{"name":"%s_postgres-age-data"}}}\\n\' "$proj" "$proj"\n'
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
    _source_cli_and_run(f'_write_psql_shim "{shim_dir}"', env, check=True)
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
    script = "_env_value GOVERNANCE_HOST_PORT 8767"
    env = os.environ.copy()
    env["GOVERNANCE_HOST_PORT"] = "18767"
    out = _source_cli_and_run(script, env, check=True)
    assert out.stdout == "18767"
    env.pop("GOVERNANCE_HOST_PORT")
    out = _source_cli_and_run(script, env, check=True)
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
    env = os.environ.copy()
    env.update(POSTGRES_USER="gov user", POSTGRES_PASSWORD="p@ss/w#rd%", POSTGRES_DB="governance")
    out = _source_cli_and_run("_migration_db_url", env, check=True)
    assert out.stdout.strip() == "postgresql://gov%20user:p%40ss%2Fw%23rd%25@localhost:5432/governance"


def test_migration_wrapper_forwards_quiescence_attestation():
    script = '''
_repo_root() { printf '/reviewed'; }
_write_psql_shim() { :; }
_migration_db_url() { printf 'postgresql://fixture/db'; }
python3() { printf '%s\\n' "$*"; }
_migrations --apply --dialectic-writers-quiesced
'''
    out = _source_cli_and_run(script)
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
_compose() {{ printf 'compose %s\\n' "$*" >> "{log}"; }}
git() {{ printf 'git %s\\n' "$*" >> "{log}"; return 0; }}
MIGRATION_SCHEMA_BEFORE="{before}"
MIGRATION_SCHEMA_AFTER="{after}"
MIGRATION_APPLY_ATTEMPTED="{attempted}"
_rollback_code /install v1 current-sha v2
'''
    out = _source_cli_and_run(script)
    assert out.returncode == 1
    calls = log.read_text()
    assert "compose stop governance-mcp lease-plane" in calls
    assert "git " not in calls
    assert "REFUSING automatic code rollback" in out.stderr


def test_update_can_rollback_when_no_protected_frontier_advanced(tmp_path):
    log = tmp_path / "rollback.log"
    script = f'''
_compose() {{ printf 'compose %s\\n' "$*" >> "{log}"; return 0; }}
git() {{ printf 'git %s\\n' "$*" >> "{log}"; return 0; }}
MIGRATION_SCHEMA_BEFORE=76
MIGRATION_SCHEMA_AFTER=76
MIGRATION_APPLY_ATTEMPTED=1
_rollback_code /install v1 current-sha v2
'''
    out = _source_cli_and_run(script)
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
_compose() {{ printf 'compose %s\\n' "$*" >> "{log}"; return 0; }}
MIGRATION_SCHEMA_BEFORE="{before}"
MIGRATION_SCHEMA_AFTER="{after}"
MIGRATION_APPLY_ATTEMPTED=1
_recover_same_target_migration_failure v2
'''
    out = _source_cli_and_run(script)
    assert out.returncode == 1
    calls = log.read_text()
    assert "compose stop governance-mcp lease-plane" in calls
    assert "compose up " not in calls
    assert "REFUSING to restart existing images" in out.stderr


def test_same_target_migration_failure_can_restart_below_frontier(tmp_path):
    log = tmp_path / "same-target.log"
    script = f'''
_compose() {{ printf 'compose %s\\n' "$*" >> "{log}"; return 0; }}
MIGRATION_SCHEMA_BEFORE=76
MIGRATION_SCHEMA_AFTER=76
MIGRATION_APPLY_ATTEMPTED=1
MIGRATION_RUNNING_BEFORE_OK=1
MIGRATION_RUNNING_BEFORE=$'postgres-age\\ngovernance-mcp'
_recover_same_target_migration_failure v2
'''
    out = _source_cli_and_run(script)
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
_compose() {{ printf 'compose %s\\n' "$*" >> "{log}"; return 0; }}
MIGRATION_SCHEMA_BEFORE=76
MIGRATION_SCHEMA_AFTER=76
MIGRATION_APPLY_ATTEMPTED=1
MIGRATION_RUNNING_BEFORE_OK=1
MIGRATION_RUNNING_BEFORE=""
_recover_same_target_migration_failure v2
'''
    out = _source_cli_and_run(script)
    assert out.returncode == 1
    assert not log.exists()
    assert "No application services were running before the update" in out.stderr


def test_same_target_migration_failure_reports_unknown_pre_state_when_ps_failed(tmp_path):
    """When the initial `compose ps` status query failed, recovery must not
    claim nothing was running or blindly build/start services."""
    log = tmp_path / "same-target.log"
    script = f'''
_compose() {{ printf 'compose %s\\n' "$*" >> "{log}"; return 0; }}
MIGRATION_SCHEMA_BEFORE=76
MIGRATION_SCHEMA_AFTER=76
MIGRATION_APPLY_ATTEMPTED=1
MIGRATION_RUNNING_BEFORE_OK=0
MIGRATION_RUNNING_BEFORE=""
_recover_same_target_migration_failure v2
'''
    out = _source_cli_and_run(script)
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
_stack_url() {{ printf 'http://stub'; }}
_deep_health_status() {{ printf '%s' "{status}"; }}
_report_health "Updated a → b."
'''
    out = _source_cli_and_run(script)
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
_compose() {{ echo "-- a dump"; }}
UNITARES_BACKUP_DIR="{backup_dir}" _backup_db v1.0.0
'''
    out = _source_cli_and_run(script)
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
_repo_root() {{ echo /repo; }}
_is_homebrew_package() {{ {"true" if homebrew else "false"}; }}
python3() {{ command python3 -c 'import json,sys; json.dump(sys.argv[2:], open(sys.argv[1], "w"))' "{record}" "$@"; }}
cmd_export "$@"
'''
    _source_cli_and_run(script, args=args, check=True)
    argv = json.loads(record.read_text())
    assert argv[0] == "/repo/scripts/ops/export_record.py"
    assert argv[1:] == expected


def test_migrate_quiesced_runs_migrations_before_image_swap_and_blocks_while_age_installed(tmp_path):
    """On an already-running postgres-age container, _migrate_quiesced runs
    backup + migrations BEFORE swapping the image, then fails closed if 'age'
    is still in pg_extension so migration 089 runs with age.so present and
    pg_dump is not broken by a premature swap."""
    events = tmp_path / "events.log"
    script = f'''
_container_postgres_mounts_match_config() {{ return 0; }}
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
    out = _run_migration_snippet(tmp_path, script)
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
    out = _run_migration_snippet(tmp_path, script)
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
    out = _run_migration_snippet(tmp_path, script)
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
_container_postgres_mounts_match_config() {{ return 0; }}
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
    out = _run_migration_snippet(
        tmp_path,
        script,
        db_url="postgresql://unitares-app:pw@localhost:5432/unitares-prod",
    )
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
    out = _run_migration_snippet(tmp_path, script)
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
_container_postgres_mounts_match_config() {{ return 0; }}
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
    out = _run_migration_snippet(tmp_path, script)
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
_container_postgres_mounts_match_config() {{ return 0; }}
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
    out = _run_migration_snippet(tmp_path, script)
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
_container_postgres_mounts_match_config() {{ return 0; }}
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
    out = _run_migration_snippet(tmp_path, script)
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
_container_postgres_mounts_match_config() {{ return 0; }}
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
    out = _run_migration_snippet(tmp_path, script)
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
_container_postgres_mounts_match_config() {{ return 0; }}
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
    out = _run_migration_snippet(
        tmp_path,
        script,
        db_url="postgresql://unitares-app:pw@localhost:5432/unitares-prod",
    )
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
    out = _source_cli_and_run(script)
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
    script = '''
_migration_db_url() { echo "postgresql://postgres:postgres@localhost:5432/governance"; }
_compose() {
    case "$*" in
        *"pg_db_role_setting"*) echo c ;;
        *"pg_file_settings"*) echo t ;;
        *) return 2 ;;
    esac
}
_db_has_age_preload
'''
    preload_out = _source_cli_and_run(script)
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
        "services": {"postgres-age": pg_service},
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
            "services": {"postgres-age": pg_service},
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
    helper_res = _source_cli_and_run(
        f"""
        _repo_root() {{ printf '%s' "{repo}"; }}
        _compose() {{ docker compose "$@"; }}
        meta=$(_compose_postgres_meta)
        printf '%s\\n' "$meta"
        _container_postgres_mounts_match_config
        """,
        env=env,
        cli_path=repo / "scripts" / "unitares",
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
    upd_res = _run_migration_snippet(
        tmp_path,
        """
        _compose() { docker compose "$@"; }
        _env_value() { echo "$2"; }
        _wait_for_postgres() { return 0; }
        _db_schema_version() { echo "89"; }
        _migrations() { echo "No pending migrations."; }
        _backup_db() { BACKUP_FILE="/tmp/fake.sql"; return 0; }
        _migrate_quiesced v5.3.0
        """,
        env=env,
        cli_path=repo / "scripts" / "unitares",
        repo_root=repo,
        db_url="postgresql://postgres:postgres@localhost/governance",
        timeout=60,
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

    def _run_cluster_quiesced():
        return _run_migration_snippet(
            tmp_path,
            """
            _compose() { docker compose "$@"; }
            _env_value() { echo "$2"; }
            _wait_for_postgres() { return 0; }
            _db_schema_version() { echo "89"; }
            _migrations() { echo "No pending migrations."; }
            _backup_db() { BACKUP_FILE="/tmp/fake.sql"; return 0; }
            _migrate_quiesced v5.3.0
            """,
            env=env,
            cli_path=repo / "scripts" / "unitares",
            repo_root=repo,
            db_url="postgresql://postgres:p%40ss%2Fw@localhost:5432/governance",
            timeout=60,
        )

    log.unlink(missing_ok=True)
    res_upd = _run_cluster_quiesced()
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
    res_both = _run_cluster_quiesced()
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
        res = _source_cli_and_run(script)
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


@pytest.mark.parametrize(
    ("compose_pg", "container_config", "expected_pgdata"),
    [
        (
            {"command": 'postgres -D "/pgdata/custom dir"'},
            {"Cmd": ["postgres", "-D", "/pgdata/custom dir"]},
            "/pgdata/custom dir",
        ),
        (
            {"command": ["postgres", "--data-directory='/pgdata/flag'"]},
            {"Cmd": ["postgres", "-c", "data_directory=/pgdata/flag"]},
            "/pgdata/flag",
        ),
        (
            {"entrypoint": 'sh -c "exec postgres -D \'/pgdata/shell\'"'},
            {"Entrypoint": ["bash", "-lc", "postgres --data_directory '/pgdata/shell'"]},
            "/pgdata/shell",
        ),
        (
            {
                "entrypoint": ["/bin/sh", "-c"],
                "command": ["exec postgres -D /pgdata/split-shell"],
            },
            {
                "Entrypoint": ["/bin/sh", "-c"],
                "Cmd": ["exec postgres --data-directory=/pgdata/split-shell"],
            },
            "/pgdata/split-shell",
        ),
        (
            {
                "entrypoint": ["docker-entrypoint.sh", "postgres", "-D", "/pgdata/ep-overridden"],
                "command": ["-D", "/pgdata/cmd-wins"],
            },
            {
                "Entrypoint": ["docker-entrypoint.sh", "postgres", "-D", "/pgdata/ep-overridden"],
                "Cmd": ["-D", "/pgdata/cmd-wins"],
            },
            "/pgdata/cmd-wins",
        ),
        (
            {"environment": {"PGDATA": "/pgdata/env-dict"}},
            {"Env": ["FOO=1", "PGDATA=/pgdata/env-dict"]},
            "/pgdata/env-dict",
        ),
        (
            {"environment": ["PGDATA=/pgdata/env-list"]},
            {"Env": {"PGDATA": "/pgdata/env-list"}},
            "/pgdata/env-list",
        ),
    ],
)
def test_pgdata_prelude_resolves_compose_and_container_edge_cases_identically(
    tmp_path, compose_pg, container_config, expected_pgdata
):
    """Compose config and live container inspection share _pgdata_python_prelude()
    and must resolve quoted -D, --data-directory=..., sh -c 'postgres -D ...',
    split entrypoint+command wrappers, and dict vs list PGDATA environments identically."""
    cfg_file = tmp_path / "cfg.json"
    inspect_file = tmp_path / "inspect.json"
    cfg_file.write_text(
        json.dumps(
            {
                "name": "pgdata_edge",
                "services": {
                    "postgres-age": {
                        **compose_pg,
                        "volumes": [
                            {
                                "type": "volume",
                                "source": "pgdata-vol",
                                "target": "/pgdata",
                            }
                        ],
                    }
                },
                "volumes": {"pgdata-vol": {"name": "pgdata_edge_vol"}},
            }
        )
    )
    inspect_file.write_text(
        json.dumps(
            {
                "Mounts": [
                    {
                        "Type": "volume",
                        "Name": "pgdata_edge_vol",
                        "Destination": "/pgdata",
                    }
                ],
                "Config": container_config,
            }
        )
    )
    res = _source_cli_and_run(
        f"""
        _repo_root() {{ printf '%s' "{tmp_path}"; }}
        _compose() {{
            case "$*" in
                "config --format json") cat "{cfg_file}" ;;
                "ps -a -q postgres-age") echo "cid-pg" ;;
            esac
        }}
        docker() {{
            case "$*" in
                "inspect --format"*Mounts*) cat "{inspect_file}" ;;
            esac
        }}
        meta=$(_compose_postgres_meta)
        printf '%s\\n' "$meta"
        _container_postgres_mounts_match_config
        """
    )
    assert res.returncode == 0, res.stderr
    assert f"pgdata={expected_pgdata}" in res.stdout.splitlines()
    assert "volume=pgdata_edge_vol|/pgdata" in res.stdout.splitlines()


def test_split_entrypoint_and_command_shell_wrapper_resolves_pgdata_and_age_preload(
    tmp_path,
):
    """Split Docker `entrypoint: ['/bin/sh', '-c']` + `command: ['exec postgres ...']`
    must resolve both `-D /pgdata/custom` and `-c shared_preload_libraries=age`."""
    cfg_file = tmp_path / "cfg.json"
    inspect_file = tmp_path / "inspect.json"
    cfg_file.write_text(
        json.dumps(
            {
                "name": "split_wrap",
                "services": {
                    "postgres-age": {
                        "entrypoint": ["/bin/sh", "-c"],
                        "command": [
                            "exec postgres -D /pgdata/custom -c shared_preload_libraries=age"
                        ],
                        "volumes": [
                            {
                                "type": "volume",
                                "source": "pgdata-vol",
                                "target": "/pgdata",
                            }
                        ],
                    }
                },
                "volumes": {"pgdata-vol": {"name": "split_wrap_vol"}},
            }
        )
    )
    inspect_file.write_text(
        json.dumps(
            {
                "Mounts": [
                    {
                        "Type": "volume",
                        "Name": "split_wrap_vol",
                        "Destination": "/pgdata",
                    }
                ],
                "Config": {
                    "Entrypoint": ["/bin/sh", "-c"],
                    "Cmd": [
                        "exec postgres -D /pgdata/custom -c shared_preload_libraries=age"
                    ],
                },
            }
        )
    )
    res = _source_cli_and_run(
        f"""
        _repo_root() {{ printf '%s' "{tmp_path}"; }}
        _compose() {{
            case "$*" in
                "config --format json") cat "{cfg_file}" ;;
                "ps -a -q postgres-age") echo "cid-pg" ;;
            esac
        }}
        docker() {{
            case "$*" in
                "inspect --format"*Mounts*) cat "{inspect_file}" ;;
            esac
        }}
        meta=$(_compose_postgres_meta)
        printf '%s\\n' "$meta"
        _compose_has_age_preload
        preload_rc=$?
        _container_postgres_mounts_match_config
        match_rc=$?
        printf 'preload_rc=%d match_rc=%d\\n' "$preload_rc" "$match_rc"
        """
    )
    assert res.returncode == 0, res.stderr
    lines = res.stdout.splitlines()
    assert "pgdata=/pgdata/custom" in lines
    assert "compose_age_preload=1" in lines
    assert "volume=split_wrap_vol|/pgdata" in lines
    assert "preload_rc=0 match_rc=0" in lines


def test_pgdata_helpers_need_no_tmpdir_under_bin_bash_and_fail_closed_on_empty_prelude(
    tmp_path,
):
    """Under /bin/bash (macOS Bash 3.2) with TMPDIR=/nonexistent,
    _compose_postgres_meta and _container_postgres_mounts_match_config must
    allocate zero heredoc temp files, and fail closed (exit 2) if the prelude
    helper fails or emits empty output."""
    bin_bash = Path("/bin/bash")
    if not bin_bash.exists():
        pytest.skip("/bin/bash not present")
    cfg_file = tmp_path / "cfg.json"
    inspect_file = tmp_path / "inspect.json"
    missing_tmpdir = tmp_path / "nonexistent_tmpdir"
    cfg_file.write_text(
        json.dumps(
            {
                "name": "no_tmp",
                "services": {
                    "postgres-age": {
                        "environment": {"PGDATA": "/pgdata/db"},
                        "volumes": [
                            {
                                "type": "volume",
                                "source": "pgdata-vol",
                                "target": "/pgdata",
                            }
                        ],
                    }
                },
                "volumes": {"pgdata-vol": {"name": "no_tmp_vol"}},
            }
        )
    )
    inspect_file.write_text(
        json.dumps(
            {
                "Mounts": [
                    {
                        "Type": "volume",
                        "Name": "no_tmp_vol",
                        "Destination": "/pgdata",
                    }
                ],
                "Config": {"Env": ["PGDATA=/pgdata/db"]},
            }
        )
    )
    run_env = os.environ.copy()
    run_env["UNITARES_SESSION_FILE"] = "/dev/null"
    res = subprocess.run(
        [
            str(bin_bash),
            "-c",
            f"""
            . "{CLI}" help >/dev/null || exit $?
            export TMPDIR="{missing_tmpdir}"
            _repo_root() {{ printf '%s' "{tmp_path}"; }}
            _compose() {{
                case "$*" in
                    "config --format json") cat "{cfg_file}" ;;
                    "ps -a -q postgres-age") echo "cid-pg" ;;
                esac
            }}
            docker() {{
                case "$*" in
                    "inspect --format"*Mounts*) cat "{inspect_file}" ;;
                esac
            }}
            saved_meta=$(_compose_postgres_meta) || exit $?
            printf '%s\\n' "$saved_meta"
            _container_postgres_mounts_match_config || exit $?

            # Force prelude empty output AND nonzero return -> both helpers must fail closed (rc=2),
            # testing _container_postgres_mounts_match_config's own prelude guard directly too.
            _pgdata_python_prelude() {{ :; }}
            _compose_postgres_meta && exit 91 || meta_empty_rc=$?
            _compose_postgres_meta() {{ printf '%s\\n' "$saved_meta"; }}
            _container_postgres_mounts_match_config && exit 92 || match_empty_rc=$?
            _pgdata_python_prelude() {{ return 1; }}
            _container_postgres_mounts_match_config && exit 93 || match_err_rc=$?
            printf 'fail_rcs=%d,%d,%d\\n' "$meta_empty_rc" "$match_empty_rc" "$match_err_rc"
            """,
        ],
        env=run_env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert res.returncode == 0, f"stdout={res.stdout}\nstderr={res.stderr}"
    assert res.stderr == ""
    lines = res.stdout.splitlines()
    assert "pgdata=/pgdata/db" in lines
    assert "volume=no_tmp_vol|/pgdata" in lines
    assert "fail_rcs=2,2,2" in lines


def test_harness_isolates_ambient_state_and_session_vars_and_fails_fast_on_source_error(
    tmp_path, monkeypatch
):
    """_run_migration_snippet and _source_cli_and_run must ignore ambient
    UNITARES_STATE_DIR / UNITARES_SESSION_FILE in os.environ and fail fast
    with preserved stderr if sourcing scripts/unitares fails."""
    ambient_state = tmp_path / "ambient_state"
    ambient_session = tmp_path / "ambient_session.json"
    ambient_session.write_text(
        json.dumps({"uuid": "ambient-uuid", "client_session_id": "ambient-csid"})
    )
    monkeypatch.setenv("UNITARES_STATE_DIR", str(ambient_state))
    monkeypatch.setenv("UNITARES_SESSION_FILE", str(ambient_session))

    mig_res = _run_migration_snippet(
        tmp_path,
        'printf "state=%s\\nsession=%s\\ncsid=%s\\n" "$UNITARES_STATE_DIR" "$SESSION_FILE" "$SESSION_ID"',
    )
    assert mig_res.returncode == 0, mig_res.stderr
    assert mig_res.stdout.splitlines() == [
        f"state={tmp_path / 'state'}",
        "session=/dev/null",
        "csid=",
    ]

    # Also verify an env copied from os.environ still isolates ambient state/session.
    copied_res = _run_migration_snippet(
        tmp_path,
        'printf "state=%s\\nsession=%s\\n" "$UNITARES_STATE_DIR" "$SESSION_FILE"',
        env=os.environ.copy(),
    )
    assert copied_res.returncode == 0, copied_res.stderr
    assert copied_res.stdout.splitlines() == [
        f"state={tmp_path / 'state'}",
        "session=/dev/null",
    ]

    # Broken CLI copy fails fast with preserved stderr and never runs the snippet.
    broken_cli = tmp_path / "broken_unitares"
    broken_cli.write_text("#!/usr/bin/env bash\necho 'boom during source' >&2\nreturn 7\n")
    broken_res = _source_cli_and_run(
        "echo 'SHOULD_NOT_RUN'",
        cli_path=broken_cli,
    )
    assert broken_res.returncode == 7
    assert "boom during source" in broken_res.stderr
    assert "SHOULD_NOT_RUN" not in broken_res.stdout


@pytest.mark.parametrize(
    ("cmd", "entrypoint", "compose_env", "container_env", "expected_pgdata", "expected_match"),
    [
        # Codex Round-1 [P1]: split shell wrapper referencing "$PGDATA" with explicit PGDATA in env
        (
            ['exec postgres -D "$PGDATA"'],
            ["/bin/sh", "-c"],
            {"PGDATA": "/pgdata/custom dir"},
            ["PGDATA=/pgdata/custom dir"],
            "/pgdata/custom dir",
            "/pgdata/custom dir",
        ),
        # Unquoted $PGDATA with safe path (no spaces/globs) and explicit PGDATA in env
        (
            ["exec docker-entrypoint.sh postgres -D $PGDATA"],
            ["/bin/sh", "-c"],
            {"PGDATA": "/pgdata/simple"},
            ["PGDATA=/pgdata/simple"],
            "/pgdata/simple",
            "/pgdata/simple",
        ),
        # Braced ${CUSTOM_PG_ROOT} expanded inside double-quoted pure simple command
        (
            ['exec postgres --data-directory="${CUSTOM_PG_ROOT}/cluster"'],
            ["bash", "-lc"],
            {"CUSTOM_PG_ROOT": "/pgdata"},
            ["CUSTOM_PG_ROOT=/pgdata"],
            "/pgdata/cluster",
            "/pgdata/cluster",
        ),
        # Codex Round-3 [P1]: POSIX word-start '#' comment discards trailing '# -D /pgdata/other'
        (
            ["exec postgres # -D /pgdata/other"],
            ["/bin/sh", "-c"],
            {"PGDATA": "/pgdata/real"},
            ["PGDATA=/pgdata/real"],
            "/pgdata/real",
            "/pgdata/real",
        ),
        # Mid-word '#' is NOT a POSIX shell comment and must be preserved
        (
            ["exec postgres -D /pgdata/foo#bar"],
            ["/bin/sh", "-c"],
            {},
            [],
            "/pgdata/foo#bar",
            "/pgdata/foo#bar",
        ),
        # Codex Round-3 [P2]: data directory named 'sh' before '-c shared_preload_libraries=...'
        (
            ["postgres", "-D", "/pgdata/sh", "-c", "shared_preload_libraries=pg_stat_statements"],
            [],
            {},
            [],
            "/pgdata/sh",
            "/pgdata/sh",
        ),
        # Nested entrypoint wrapper: sh -c "exec docker-entrypoint.sh sh -c 'exec postgres -D ...'"
        (
            [],
            [
                "sh",
                "-c",
                'exec docker-entrypoint.sh sh -c "exec postgres -D /pgdata/nested -c shared_preload_libraries=pg_stat_statements"',
            ],
            {"PGDATA": "/pgdata/old"},
            ["PGDATA=/pgdata/old"],
            "/pgdata/nested",
            "/pgdata/nested",
        ),
    ],
)
def test_shell_wrapper_expands_pgdata_env_refs_and_fails_closed_on_unknown(
    tmp_path, cmd, entrypoint, compose_env, container_env, expected_pgdata, expected_match
):
    """Pure simple-command shell wrappers referencing explicitly declared $VAR / ${VAR}
    expand safely outside single quotes, while unset/image-dependent defaults, compound
    assignments, and unknown variables fail closed (rc=2)."""
    vol_target = "/var/lib/postgresql" if expected_match == "/var/lib/postgresql" else "/pgdata"
    cfg_json = json.dumps(
        {
            "name": "env_exp_proj",
            "services": {
                "postgres-age": {
                    "entrypoint": entrypoint,
                    "command": cmd,
                    "environment": compose_env,
                    "volumes": [
                        {"type": "volume", "source": "pg_vol", "target": vol_target}
                    ],
                }
            },
            "volumes": {"pg_vol": {"name": "env_exp_vol"}},
        }
    )
    inspect_json = json.dumps(
        {
            "Mounts": [
                {"Type": "volume", "Name": "env_exp_vol", "Destination": vol_target}
            ],
            "Config": {
                "Entrypoint": entrypoint,
                "Cmd": cmd,
                "Env": container_env,
            },
        }
    )
    cfg_file = tmp_path / "cfg.json"
    inspect_file = tmp_path / "inspect.json"
    cfg_file.write_text(cfg_json)
    inspect_file.write_text(inspect_json)

    res = _source_cli_and_run(
        f"""
        _repo_root() {{ printf '%s' "{tmp_path}"; }}
        _compose() {{
            case "$*" in
                "config --format json") cat "{cfg_file}" ;;
                "ps -a -q postgres-age") echo "cid-env" ;;
            esac
        }}
        docker() {{
            case "$*" in
                "inspect --format"*Mounts*) cat "{inspect_file}" ;;
            esac
        }}
        _compose_postgres_meta || exit $?
        _container_postgres_mounts_match_config || exit $?
        """
    )
    assert res.returncode == 0, f"stdout={res.stdout}\nstderr={res.stderr}"
    out_lines = res.stdout.splitlines()
    assert f"pgdata={expected_pgdata}" in out_lines
    assert f"pgdata_match={expected_match}" in out_lines
    assert f"volume=env_exp_vol|{vol_target}" in out_lines


@pytest.mark.parametrize(
    ("bad_cmd", "bad_entrypoint", "bad_env"),
    [
        # Codex Round-2 [P1] #1: ${PGDATA:-...} when Compose omits PGDATA (image ENV unknown) -> fail closed
        (['exec postgres -D "${PGDATA:-/pgdata/fallback}"'], ["/bin/sh", "-c"], {}),
        # $PGDATA when Compose omits PGDATA (image ENV could be custom) -> fail closed
        (['exec docker-entrypoint.sh postgres -D "$PGDATA"'], ["/bin/sh", "-c"], {}),
        # Codex Round-2 [P1] #2: shell assignment before command mutates PGDATA -> fail closed
        (
            ['export PGDATA=/pgdata/new; exec postgres -D "$PGDATA"'],
            ["/bin/sh", "-c"],
            {"PGDATA": "/pgdata/old"},
        ),
        # Shell assignment mutating PGDATA without -D flag -> fail closed
        (
            ["export PGDATA=/pgdata/new; exec postgres"],
            ["/bin/sh", "-c"],
            {"PGDATA": "/pgdata/old"},
        ),
        # Compound multi-statement shell script -> fail closed
        (
            ["echo starting; exec postgres -D /pgdata/literal"],
            ["/bin/sh", "-c"],
            {},
        ),
        # Missing -c script operand -> fail closed
        (
            [],
            ["/bin/sh", "-c"],
            {"PGDATA": "/pgdata/custom"},
        ),
        # Multiline script after '#' comment must fail closed
        (
            ['exec postgres # comment\nexport PGDATA=/pgdata/new; exec postgres -D "$PGDATA"'],
            ["/bin/sh", "-c"],
            {"PGDATA": "/pgdata/old"},
        ),
        # Direct execve '/usr/bin/env PGDATA=...' mutator must fail closed
        (
            ["PGDATA=/pgdata/new", "postgres"],
            ["/usr/bin/env"],
            {"PGDATA": "/pgdata/old"},
        ),
        # Unquoted multi-word $OPTS expansion could supply options and must fail closed (rc=2)
        (
            ["exec postgres $OPTS"],
            ["/bin/sh", "-c"],
            {"PGDATA": "/pgdata/old", "OPTS": "-D /pgdata/new -c shared_preload_libraries=age"},
        ),
        # Unset non-flag $OPTS token in shell command must also fail closed (rc=2)
        (
            ["exec postgres $UNSET_OPTS"],
            ["/bin/sh", "-c"],
            {"PGDATA": "/pgdata/old"},
        ),
        # Unquoted glob/tilde/brace expansion in shell command must fail closed (rc=2)
        (
            ['exec postgres -D "$ROOT"/cluster?'],
            ["/bin/sh", "-c"],
            {"ROOT": "/pgdata"},
        ),
        (
            ["exec postgres -D /pgdata/cluster*"],
            ["/bin/sh", "-c"],
            {},
        ),
        (
            ["exec postgres -D ~/pgdata"],
            ["/bin/sh", "-c"],
            {},
        ),
        (
            ["exec postgres -D /pgdata/{a,b}"],
            ["bash", "-c"],
            {},
        ),
        # Inline simple-command assignment prefix PGDATA=/new postgres -D "$PGDATA" -> fail closed
        (
            ['PGDATA=/pgdata/new postgres -D "$PGDATA"'],
            ["/bin/sh", "-c"],
            {"PGDATA": "/pgdata/old"},
        ),
        # env mutator command prefix -> fail closed
        (
            ['env PGDATA=/pgdata/new postgres -D "$PGDATA"'],
            ["/bin/sh", "-c"],
            {"PGDATA": "/pgdata/old"},
        ),
        # Unquoted $PGDATA whose value contains spaces (POSIX IFS word-splitting mismatch) -> fail closed
        (
            ["exec postgres -D $PGDATA"],
            ["/bin/sh", "-c"],
            {"PGDATA": "/pgdata/custom dir"},
        ),
        # Dynamic/compound preload variable -> fail closed (rc=2) instead of false compose_age_preload=0
        (
            ['export LIBS=age; exec postgres -D /pgdata/db -c shared_preload_libraries="$LIBS"'],
            ["/bin/sh", "-c"],
            {},
        ),
        # Unknown variable in shell wrapper must fail closed (rc=2)
        (['exec postgres -D "$UNKNOWN_PG_DIR"'], ["/bin/sh", "-c"], {}),
        # Mid-path unknown variable must fail closed even though path starts with '/'
        (['exec postgres -D "/pgdata/$UNKNOWN_SUBDIR/db"'], ["/bin/sh", "-c"], {}),
        # Single-quoted '$PGDATA' inside sh -c is not shell-expanded and must fail closed
        (["exec postgres -D '$PGDATA'"], ["/bin/sh", "-c"], {"PGDATA": "/pgdata/custom"}),
        # Non-shell execve ['postgres', '-D', '$PGDATA'] does not expand env and must fail closed
        (["-D", "$PGDATA"], ["postgres"], {"PGDATA": "/pgdata/custom"}),
        # Command substitution $(...) inside path must fail closed
        (['exec postgres -D "/pgdata/$(whoami)"'], ["/bin/sh", "-c"], {}),
    ],
)
def test_shell_wrapper_fails_closed_on_unexpanded_or_unsafe_pgdata_refs(
    tmp_path, bad_cmd, bad_entrypoint, bad_env
):
    cfg_file = tmp_path / "bad_cfg.json"
    cfg_file.write_text(
        json.dumps(
            {
                "name": "bad_env_proj",
                "services": {
                    "postgres-age": {
                        "entrypoint": bad_entrypoint,
                        "command": bad_cmd,
                        "environment": bad_env,
                        "volumes": [
                            {"type": "volume", "source": "pg_vol", "target": "/pgdata"}
                        ],
                    }
                },
                "volumes": {"pg_vol": {"name": "bad_env_vol"}},
            }
        )
    )
    res = _source_cli_and_run(
        f"""
        _repo_root() {{ printf '%s' "{tmp_path}"; }}
        _compose() {{ cat "{cfg_file}"; }}
        _compose_postgres_meta && exit 99 || rc=$?
        printf 'rc=%d\\n' "$rc"
        """
    )
    assert res.returncode == 0, res.stderr
    assert res.stdout.strip() == "rc=2"
