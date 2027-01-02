"""Notices to the BEAM intake about check-ins this server handles itself."""

import asyncio
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from types import SimpleNamespace

import pytest

from src.services import checkin_intake_notices as notices

FLAG = "UNITARES_CHECKIN_INTAKE_NOTICES"


ARGUMENTS = {"response_text": "private words", "client_session_id": "s3cret"}


def _ctx(**fields):
    fields.setdefault("arguments", {})
    return SimpleNamespace(agent_uuid="agent-credential", **fields)


def _receipt(**fields):
    return SimpleNamespace(**{
        "checkpoint_id": "cp-1", "identity_id": 7, "seq": 3, "replayed": False, **fields,
    })


def _reply(**payload):
    return [SimpleNamespace(text=json.dumps(payload))]


@pytest.fixture
def sent(monkeypatch):
    out = []
    monkeypatch.setenv(FLAG, "1")
    monkeypatch.setattr(notices, "_sender", SimpleNamespace(send=out.append))
    return out


def _run(ctx=None, reply=None, raises=None, name="sync_state", arguments=ARGUMENTS):
    async def answer():
        if ctx is not None:
            notices.note_handler_reached(ctx)
        if raises:
            raise raises
        return reply

    return asyncio.run(notices.with_notices(name, arguments, answer))


@pytest.mark.parametrize("value", [None, "", "0", "true", "observe"])
def test_off_sends_nothing_and_starts_no_thread(monkeypatch, value):
    monkeypatch.delenv(FLAG, raising=False)
    if value is not None:
        monkeypatch.setenv(FLAG, value)
    posted = []
    sender = notices.NoticeSender(post=posted.append)
    monkeypatch.setattr(notices, "_sender", sender)

    assert _run(_ctx(), reply="same") == "same"
    assert (posted, sender._thread, sender._n) == ([], None, 0)


def test_accepted_check_in_sends_arrival_then_outcome(sent):
    reply = _reply(success=True)
    ctx = _ctx(checkpoint_receipt=_receipt(), checkpoint_assessment_status="completed")
    assert _run(ctx, reply=reply) is reply

    arrival, outcome = sent
    assert arrival["kind"] == "arrival"
    assert 0 <= outcome.pop("before_handler_ms") <= outcome.pop("elapsed_ms")
    assert outcome == {
        "kind": "outcome", "id": arrival["id"], "result": "accepted", "code": None,
        "checkpoint_id": "cp-1", "identity": 7, "seq": 3, "assessed": True,
    }


def test_accepted_but_not_assessed_carries_what_the_caller_was_told(sent):
    _run(_ctx(checkpoint_receipt=_receipt()), reply=_reply(error_code="TIMEOUT"))
    _run(_ctx(checkpoint_receipt=_receipt()), reply={"success": False, "error_code": "TIMEOUT"})
    with pytest.raises(asyncio.CancelledError):
        _run(_ctx(checkpoint_receipt=_receipt()), raises=asyncio.CancelledError())
    assert [(o["result"], o["assessed"], o["code"]) for o in sent[1::2]] == [
        ("accepted", False, "TIMEOUT"), ("accepted", False, "TIMEOUT"),
        ("accepted", False, "CancelledError"),
    ]


def test_unconfirmed_post_acceptance_healthy_reply_does_not_log_healthy_as_error_code(sent):
    """Unconfirmed finish_checkpoint_assessment replies carry status='healthy';
    that EISV label must never fall through into codes_after_acceptance."""
    reply_with_checkpoint = _reply(
        success=True,
        status="healthy",
        checkpoint={
            "status": "accepted",
            "checkpoint_id": "cp-1",
            "assessment": {"assessor": "eisv-sync-v1", "status": "unconfirmed"},
        },
    )
    _run(
        _ctx(checkpoint_receipt=_receipt(), checkpoint_assessment_status="unconfirmed"),
        reply=reply_with_checkpoint,
    )
    # Even when the serialized reply omits the nested checkpoint block, ctx
    # marks the assessment unconfirmed and top-level status='healthy' is ignored.
    _run(
        _ctx(checkpoint_receipt=_receipt(), checkpoint_assessment_status="unconfirmed"),
        reply={"success": True, "status": "healthy"},
    )
    # And a reply with an explicit error_code beside status='healthy' keeps its error_code.
    _run(
        _ctx(checkpoint_receipt=_receipt(), checkpoint_assessment_status="failed"),
        reply={"success": False, "status": "healthy", "error_code": "CHECKPOINT_ASSESSMENT_FAILED"},
    )

    assert [(o["result"], o["assessed"], o["code"]) for o in sent[1::2]] == [
        ("accepted", False, "unconfirmed"),
        ("accepted", False, "unconfirmed"),
        ("accepted", False, "CHECKPOINT_ASSESSMENT_FAILED"),
    ]


@pytest.mark.parametrize("payload, expected", [
    ({"success": True, "status": "healthy"}, None),
    ({"success": True, "status": "moderate"}, None),
    ({"success": True, "status": "critical"}, None),
    ({"success": True, "status": "identity_required"}, "identity_required"),
    ({"success": False, "status": "paused"}, "paused"),
    ({"success": True, "refused": True, "status": "waiting_input"}, "waiting_input"),
    ({"success": True, "status": "healthy", "checkpoint": {"status": "unconfirmed"}}, "unconfirmed"),
    (
        {
            "success": True,
            "status": "healthy",
            "checkpoint": {"status": "accepted", "assessment": {"status": "unconfirmed"}},
        },
        "unconfirmed",
    ),
])
def test_error_code_ignores_non_error_health_status(payload, expected):
    assert notices._error_code(payload) == expected
    assert notices._error_code(_reply(**payload)) == expected


def test_a_notice_holds_no_text_session_or_agent_id(sent):
    _run(_ctx(checkpoint_receipt=_receipt()), reply=_reply())
    written = json.dumps(sent)
    for private in ("private words", "s3cret", "agent-credential"):
        assert private not in written


@pytest.mark.parametrize("fields, reply, expected", [
    ({"checkpoint_receipt": _receipt(replayed=True)}, _reply(), ("replayed", None)),
    ({}, _reply(error_code="AGENT_ARCHIVED"), ("refused", "AGENT_ARCHIVED")),
    ({"checkpoint_unconfirmed": True}, _reply(error_code="DATABASE_ERROR"),
     ("unconfirmed", "DATABASE_ERROR")),
    ({}, None, ("refused", None)),
    # Refused before its handler, in the shape the REST gate returns.
    (None, {"success": True, "status": "identity_required"}, ("refused", "identity_required")),
])
def test_other_results(sent, fields, reply, expected):
    _run(None if fields is None else _ctx(**fields), reply=reply)
    assert (sent[1]["result"], sent[1]["code"]) == expected


@pytest.mark.parametrize("raised, result", [
    (asyncio.CancelledError(), "cancelled"), (RuntimeError("x"), "raised"),
])
def test_what_is_raised_is_reported_and_still_raised(sent, raised, result):
    with pytest.raises(type(raised)):
        _run(_ctx(), raises=raised)
    assert (sent[1]["result"], sent[1]["code"]) == (result, type(raised).__name__)


@pytest.mark.parametrize("name, arguments", [
    ("check_working_state", {}),
    ("use_tool", {"tool_name": "sync_state"}),
    ("no_such_tool", {}),
])
def test_what_is_not_a_check_in_is_not_reported(sent, name, arguments):
    assert _run(reply="same", name=name, arguments=arguments) == "same"
    assert sent == []


@pytest.mark.parametrize("handled, result", [
    (None, "accepted"), (False, "accepted"), (True, "lookup"),
])
def test_the_handler_says_whether_it_was_a_lookup(sent, handled, result):
    """Whatever the caller wrapped: these arguments say the opposite."""
    ctx = _ctx(checkpoint_receipt=_receipt(), arguments={"receipt_only": handled})
    _run(ctx, reply=_reply(), arguments={"kwargs": {"receipt_only": not handled}})
    assert [n["kind"] for n in sent] == ["arrival", "outcome"]
    assert sent[1]["result"] == result


def test_a_refusal_the_rest_route_raises_is_a_refusal(sent):
    from src.services.http_request_parser import HttpToolRequestError

    refusal = HttpToolRequestError(
        {"success": False, "error": "no", "error_type": "AgentTokenUnbound"}, status_code=403,
    )
    with pytest.raises(HttpToolRequestError):
        _run(raises=refusal)
    assert (sent[1]["result"], sent[1]["code"]) == ("refused", "AgentTokenUnbound")


@pytest.mark.parametrize("value", [None, ""])
def test_without_an_address_the_lease_plane_port_is_used(monkeypatch, value):
    monkeypatch.delenv("LEASE_PLANE_BASE_URL", raising=False)
    if value is not None:
        monkeypatch.setenv("LEASE_PLANE_BASE_URL", value)
    monkeypatch.setenv("LEASE_PLANE_BEARER_TOKEN", "b")
    opened = []

    def connection(host, port, timeout):
        opened.append((host, port))
        raise OSError

    monkeypatch.setattr(notices.http.client, "HTTPConnection", connection)
    with pytest.raises(OSError):
        notices._post({})
    assert opened == [("127.0.0.1", 8788)]


def test_nested_entry_points_report_one_check_in(sent):
    async def outer():
        return await notices.with_notices("process_agent_update", {}, inner)

    async def inner():
        notices.note_handler_reached(_ctx(checkpoint_receipt=_receipt()))
        return _reply()

    asyncio.run(notices.with_notices("sync_state", {}, outer))
    assert [n["kind"] for n in sent] == ["arrival", "outcome"]
    assert sent[1]["result"] == "accepted"


def test_check_ins_at_the_same_time_keep_their_own_receipts(sent):
    async def one(seq):
        async def answer():
            await asyncio.sleep(0)
            notices.note_handler_reached(_ctx(checkpoint_receipt=_receipt(seq=seq)))
            await asyncio.sleep(0)
            return _reply()

        await notices.with_notices("sync_state", {"response_text": "x" * seq}, answer)

    async def both():
        await asyncio.gather(one(10), one(20))

    asyncio.run(both())
    sizes = {n["id"]: n["bytes"] for n in sent if n["kind"] == "arrival"}
    seqs = {n["id"]: n["seq"] for n in sent if n["kind"] == "outcome"}
    assert sizes.keys() == seqs.keys()
    assert sorted(zip(seqs.values(), (sizes[i] for i in seqs))) == [
        (10, min(sizes.values())), (20, max(sizes.values())),
    ]


def test_a_sender_that_fails_does_not_touch_the_reply(monkeypatch):
    def boom(_notice):
        raise RuntimeError("no")

    monkeypatch.setenv(FLAG, "1")
    monkeypatch.setattr(notices, "_sender", SimpleNamespace(send=boom))
    assert _run(_ctx(), reply="same") == "same"


@pytest.mark.parametrize("arguments", [
    {"response_text": "plain " * 100, "complexity": 0.3, "tags": ["a", "b"], "x": None},
    {"response_text": "漢字" * 1000},
    {"response_text": 'x\n"\\' * 1000},
    {"response_text": "\x00\x1b" * 1000},
])
def test_size_is_close_to_what_is_stored(arguments):
    stored = len(json.dumps(arguments, ensure_ascii=False).encode())
    assert abs(notices._size(arguments) - stored) <= 0.02 * stored + 10


def test_a_full_queue_drops_counts_and_never_waits():
    release, entered, posted = threading.Event(), threading.Event(), []

    def post(body):
        entered.set()
        release.wait(5)
        posted.append(body)
        return True

    sender = notices.NoticeSender(post=post, limit=2)
    sender.send({})
    assert entered.wait(5)
    for _ in range(4):
        sender.send({})
    assert sender.unacknowledged == 2
    release.set()
    sender._queue.join()
    sender.send({})
    sender._queue.join()

    # 4 and 5 are missing, and the notice after them says two were lost.
    assert [b["n"] for b in posted] == [1, 2, 3, 6]
    assert posted[-1]["unacknowledged"] == 2


@pytest.mark.parametrize("post", [lambda _b: False, lambda _b: 1 / 0])
def test_a_failed_post_is_counted_logged_once_and_not_repeated(post, monkeypatch):
    warnings = []
    monkeypatch.setattr(notices.logger, "warning", lambda *args: warnings.append(args))
    calls = []
    sender = notices.NoticeSender(post=lambda b: calls.append(b) or post(b))
    sender.send({})
    sender.send({})
    sender._queue.join()
    assert (len(calls), sender.unacknowledged) == (2, 2)
    assert len(warnings) == 1


def test_post_reaches_the_route_with_the_bearer(monkeypatch):
    seen = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            seen.append((self.path, self.headers["Authorization"], json.loads(body)))
            self.send_response(202 if len(seen) == 1 else 404)
            self.end_headers()

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        monkeypatch.setenv("LEASE_PLANE_BASE_URL", f"http://127.0.0.1:{server.server_port}/")
        monkeypatch.setenv("LEASE_PLANE_BEARER_TOKEN", "b")
        assert notices._post({"n": 1}) is True
        assert notices._post({"n": 2}) is False
        monkeypatch.delenv("LEASE_PLANE_BEARER_TOKEN")
        assert notices._post({"n": 3}) is False
    finally:
        server.shutdown()
        server.server_close()
    assert seen[0] == ("/v1/checkin-intake/notice", "Bearer b", {"n": 1})
    assert len(seen) == 2


def test_the_rest_route_reports_a_check_in(sent, monkeypatch):
    from starlette.applications import Starlette
    from starlette.routing import Route
    from starlette.testclient import TestClient

    from src.http_routes import tools

    async def in_context(request, name, arguments, session, scope):
        from src.mcp_handlers import core

        handler = core.handle_process_agent_update
        return json.loads((await handler(arguments))[0].text)

    async def workflow(ctx, serializer=None):
        raise ValueError("bad field")

    from src.mcp_handlers import core

    monkeypatch.setattr(core, "run_process_update_workflow", workflow)
    monkeypatch.setattr(tools, "_execute_http_tool_in_context", in_context)
    monkeypatch.setattr(tools.access, "_check_http_auth", lambda *a, **k: True)

    async def session(*_args, **_kwargs):
        return None

    monkeypatch.setattr(tools, "_inject_http_client_session", session)
    app = Starlette(routes=[Route("/v1/tools/call", tools.http_call_tool, methods=["POST"])])
    app.state._http_api_mcp_server_name = "t"

    async def with_name(scope, receive, send):
        scope.setdefault("state", {})["_http_api_mcp_server_name"] = "t"
        await app(scope, receive, send)

    reply = TestClient(with_name).post(
        "/v1/tools/call", json={"name": "sync_state", "arguments": {"response_text": "x"}},
    )
    assert reply.status_code == 200
    assert [n["kind"] for n in sent] == ["arrival", "outcome"]
    assert (sent[1]["result"], sent[1]["code"]) == ("refused", "INVALID_PARAM")


def test_the_dispatcher_reports_a_check_in_refused_before_its_handler(sent, monkeypatch):
    from src import mcp_handlers
    from src.mcp_handlers import middleware

    async def refuse(name, arguments, ctx):
        return _reply(error_code="RATE_LIMIT_EXCEEDED")

    monkeypatch.setattr(middleware, "PRE_DISPATCH_STEPS", [refuse])
    asyncio.run(mcp_handlers.dispatch_tool("sync_state", {"response_text": "x"}))
    assert (sent[1]["result"], sent[1]["code"]) == ("refused", "RATE_LIMIT_EXCEEDED")
