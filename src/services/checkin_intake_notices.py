"""Tell the BEAM check-in intake about check-ins this server is handling.

Stage 1 of ``docs/proposals/active/checkin-intake-on-beam-v0.md`` §5. Off unless
``UNITARES_CHECKIN_INTAKE_NOTICES=1``. One notice is sent when a check-in reaches
the server, before its identity is resolved, and one with its outcome. They
change nothing about the check-in: its path and reply are the same whether the
notice arrives, is lost, or cannot be built.

A notice holds sizes, numbers and codes. It holds no report text, session id or
agent id: an agent's id is its credential, so the database's identity number is
sent in its place.

Notices go through one bounded queue to one thread, which keeps them in order.
A full queue or a failed request is counted and never tried again, and the count
goes out with later notices. "Unacknowledged" is the exact word: a notice whose
answer took too long may have been stored. Notices still queued when the process
ends are gone and in no count, so the receiving side's totals have to be compared
with the checkpoint ledger before anything is concluded from them.
"""

from __future__ import annotations

import contextvars
import http.client
import json
import os
import queue
import re
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Dict, Optional
from urllib.parse import urlsplit
from uuid import uuid4

from src.logging_utils import get_logger
from src.services.http_request_parser import HttpToolRequestError

logger = get_logger(__name__)

_PATH = "/v1/checkin-intake/notice"
_QUEUE_LIMIT = 1000
_TIMEOUT_S = 2.0
_WARN_EVERY_S = 300.0


def notices_enabled() -> bool:
    """Whether check-ins are reported to the BEAM intake, for observation only."""
    return os.getenv("UNITARES_CHECKIN_INTAKE_NOTICES", "") == "1"


def _post(body: Dict[str, Any]) -> bool:
    bearer = os.getenv("LEASE_PLANE_BEARER_TOKEN") or ""
    if not bearer:
        return False
    url = urlsplit(os.getenv("LEASE_PLANE_BASE_URL") or "http://127.0.0.1:8788")
    kind = http.client.HTTPSConnection if url.scheme == "https" else http.client.HTTPConnection
    connection = kind(url.hostname or "127.0.0.1", url.port, timeout=_TIMEOUT_S)
    try:
        connection.request(
            "POST",
            url.path.rstrip("/") + _PATH,
            body=json.dumps(body).encode(),
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {bearer}"},
        )
        return connection.getresponse().status == 202
    finally:
        connection.close()


class NoticeSender:
    """Numbers notices, queues them, and posts them from one thread."""

    def __init__(
        self,
        post: Callable[[Dict[str, Any]], bool] = _post,
        limit: int = _QUEUE_LIMIT,
    ) -> None:
        self._post = post
        self._queue: queue.Queue[Dict[str, Any]] = queue.Queue(maxsize=limit)
        self._lock = threading.Lock()
        self._thread: Optional[threading.Thread] = None
        self._sender = uuid4().hex
        self._n = 0
        self.unacknowledged = 0
        self._warned_at: Optional[float] = None

    def _not_acknowledged(self, why: str) -> None:
        """Count one under the lock. Say so in the log now and then: if every
        notice fails, the receiving side has nothing that could show it."""
        self.unacknowledged += 1
        now = time.monotonic()
        if self._warned_at is None or now - self._warned_at >= _WARN_EVERY_S:
            self._warned_at = now
            logger.warning(
                "check-in notice not acknowledged by the intake (%s); %d so far",
                why, self.unacknowledged,
            )

    def send(self, notice: Dict[str, Any]) -> None:
        # Numbered and queued under one lock, so numbers leave in order.
        with self._lock:
            self._n += 1
            try:
                self._queue.put_nowait({**notice, "sender": self._sender, "n": self._n})
            except queue.Full:
                self._not_acknowledged("queue full")
                return
            if self._thread is None:
                self._thread = threading.Thread(
                    target=self._run, name="checkin-intake-notices", daemon=True
                )
                self._thread.start()

    def _run(self) -> None:
        while True:
            notice = self._queue.get()
            try:
                stored = self._post({**notice, "unacknowledged": self.unacknowledged})
                why = "refused"
            except Exception as exc:
                stored, why = False, type(exc).__name__
            if not stored:
                with self._lock:
                    self._not_acknowledged(why)
            self._queue.task_done()


_sender = NoticeSender()


@dataclass
class _CheckIn:
    """One check-in on its way through the server."""

    id: str = field(default_factory=lambda: uuid4().hex)
    started: float = field(default_factory=time.monotonic)
    handler_reached: Optional[float] = None
    ctx: Any = None


# Set while a check-in is answered, so that nested entry points send nothing.
_current: contextvars.ContextVar[Optional[_CheckIn]] = contextvars.ContextVar(
    "checkin_intake_notice", default=None
)


def note_handler_reached(ctx: Any) -> None:
    """Attach the handler's context, which will hold the receipt."""
    current = _current.get()
    if current is not None and current.ctx is None:
        current.ctx = ctx
        current.handler_reached = time.monotonic()


# JSON writes the first group as two characters and the second as six.
_SHORT_ESCAPES = re.compile(r'["\\\n\r\t\b\f]')
_LONG_ESCAPES = re.compile(r"[\x00-\x07\x0b\x0e-\x1f]")


def _text_size(text: str) -> int:
    size = len(text) if text.isascii() else len(text.encode("utf-8", "replace"))
    return 2 + size + _SHORT_ESCAPES.subn("", text)[1] + 5 * _LONG_ESCAPES.subn("", text)[1]


def _size(value: Any) -> int:
    """About how many bytes the value takes as JSON, without building it: this
    runs on the event loop, and a report can be large."""
    if isinstance(value, str):
        return _text_size(value)
    if isinstance(value, dict):
        return 2 + sum(_size(k) + _size(v) + 2 for k, v in value.items())
    if isinstance(value, (list, tuple)):
        return 2 + sum(_size(v) + 1 for v in value)
    return len(str(value))


def _is_check_in(name: str) -> bool:
    from src.mcp_handlers.tool_stability import resolve_tool_alias

    return resolve_tool_alias(name)[0] == "process_agent_update"


def _error_code(reply: Any) -> Optional[str]:
    try:
        payload = reply if isinstance(reply, dict) else json.loads(reply[0].text)
        if not isinstance(payload, dict):
            return None
        for name in ("error_code", "error_type"):
            value = payload.get(name)
            if isinstance(value, str) and value:
                return value
        # Top-level `status` carries an assessment health label (e.g. "healthy")
        # on normal success replies; only treat it as an error code when the
        # reply is an explicit refusal/failure (such as strict-identity refusal).
        status = payload.get("status")
        if isinstance(status, str) and status and (
            status == "identity_required"
            or payload.get("refused") is True
            or payload.get("success") is False
        ):
            return status
        checkpoint = payload.get("checkpoint")
        if isinstance(checkpoint, dict):
            if checkpoint.get("status") == "unconfirmed":
                return "unconfirmed"
            assessment = checkpoint.get("assessment")
            if isinstance(assessment, dict) and assessment.get("status") == "unconfirmed":
                return "unconfirmed"
    except Exception:
        pass
    return None


def _outcome(ctx: Any, reply: Any, raised: Optional[BaseException]) -> Dict[str, Any]:
    # The same tool also looks receipts up. Only the arguments its handler was
    # given say which this was, since dispatch unwraps and converts them first.
    if ctx is not None and ctx.arguments.get("receipt_only") is True:
        return {"result": "lookup"}
    receipt = getattr(ctx, "checkpoint_receipt", None)
    assessment_status = getattr(ctx, "checkpoint_assessment_status", None)
    assessed = assessment_status == "completed"
    if raised is not None:
        code: Optional[str] = type(raised).__name__
    elif receipt is not None and (assessed or receipt.replayed):
        # Not parsed: these replies can be large, and carry no error.
        code = None
    else:
        code = _error_code(reply)
        if code is None and receipt is not None and assessment_status == "unconfirmed":
            code = "unconfirmed"
    if receipt is not None:
        # Accepted says the ledger has it. A caller that was told of an error
        # shows as not assessed, with the error's code.
        return {
            "result": "replayed" if receipt.replayed else "accepted",
            "checkpoint_id": receipt.checkpoint_id,
            "identity": receipt.identity_id,
            "seq": receipt.seq,
            "assessed": assessed,
            "code": code,
        }
    # The REST route refuses by raising an error that holds its reply.
    if isinstance(raised, HttpToolRequestError) and raised.status_code < 500:
        return {"result": "refused", "code": _error_code(raised.payload)}
    if raised is not None:
        return {
            "result": "raised" if isinstance(raised, Exception) else "cancelled",
            "code": code,
        }
    if getattr(ctx, "checkpoint_unconfirmed", False):
        return {"result": "unconfirmed", "code": code}
    return {"result": "refused", "code": code}


def _send(build: Callable[[], Dict[str, Any]]) -> None:
    try:
        _sender.send(build())
    except Exception as exc:
        logger.debug("check-in notice not built: %s", type(exc).__name__)


def _starts_check_in(name: str) -> bool:
    try:
        return notices_enabled() and _current.get() is None and _is_check_in(name)
    except Exception:
        return False


async def with_notices(name: str, arguments: Any, answer: Callable[[], Awaitable[Any]]) -> Any:
    """Return ``answer()``, sending notices around it when it is a check-in."""
    if not _starts_check_in(name):
        return await answer()

    current = _CheckIn()
    _send(lambda: {"kind": "arrival", "id": current.id, "bytes": _size(arguments)})

    def outcome(reply: Any, raised: Optional[BaseException]) -> Dict[str, Any]:
        now = time.monotonic()
        reached = now if current.handler_reached is None else current.handler_reached
        return {
            "kind": "outcome",
            "id": current.id,
            "elapsed_ms": int((now - current.started) * 1000),
            "before_handler_ms": int((reached - current.started) * 1000),
            **_outcome(current.ctx, reply, raised),
        }

    token = _current.set(current)
    try:
        reply = await answer()
    except BaseException as exc:
        raised = exc
        _send(lambda: outcome(None, raised))
        raise
    finally:
        _current.reset(token)
    _send(lambda: outcome(reply, None))
    return reply
