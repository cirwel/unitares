"""Processes and fault proxies for the check-in intake drills.

Everything here is throwaway and local: a Python governance server, a lease
plane with the intake on, and a Redis, each on a free port with its files in a
temporary directory. The only shared thing is the `governance_test` database,
which is used under the same lock the test suite takes.
"""
from __future__ import annotations

import asyncio
import contextlib
import http.client
import json
import os
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from tests.test_db_utils import TEST_DB_URL, _assert_safe_test_db_name  # noqa: E402

# Python pool plus lease-plane pool plus a few made outside a pool.
DB_CONNECTIONS_PER_RIG = 12
MIX_ENV = "dev"
LIVE_PORTS = {5432, 6379, 8766, 8767, 8768, 8788, 8789}


def free_port() -> int:
    while True:
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        if port not in LIVE_PORTS:
            return port


class Proxy:
    """A TCP proxy whose `mode` decides what happens to traffic.

    pass            forward both ways
    stall           keep connections open and forward nothing
    refuse          close every connection and refuse new ones
    lose_replies    forward requests, then close instead of returning the reply

    `limit` caps connections to the target. PostgreSQL here also serves the
    live system, and a stalled client that keeps reconnecting could use up
    its connections.
    """

    def __init__(self, target: tuple[str, int], limit: int = 200):
        self.target = target
        self.limit = limit
        self.upstreams = 0
        self.peak = 0
        self.port = free_port()
        self.mode = "pass"
        self.lost_replies = 0
        self._open: set[asyncio.StreamWriter] = set()
        self._resume = asyncio.Event()
        self._resume.set()

    async def start(self):
        self._server = await asyncio.start_server(self._handle, "127.0.0.1", self.port)

    def set(self, mode: str):
        self.mode = mode
        if mode == "stall":
            self._resume.clear()
        else:
            self._resume.set()
        if mode == "refuse":
            for writer in list(self._open):
                writer.transport.abort()

    async def _handle(self, reader, writer):
        if self.mode == "refuse":
            writer.transport.abort()
            return
        self._open.add(writer)
        upstream = None
        counted = False
        try:
            # A stalled server does not take new sessions either.
            await self._resume.wait()
            if self.upstreams >= self.limit or self.mode == "refuse":
                writer.transport.abort()
                return
            self.upstreams += 1
            counted = True
            self.peak = max(self.peak, self.upstreams)
            up_reader, upstream = await asyncio.open_connection(*self.target)
            self._open.add(upstream)
            tasks = [
                asyncio.create_task(self._pump(reader, upstream, reply=False)),
                asyncio.create_task(self._pump(up_reader, writer, reply=True)),
            ]
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in tasks:
                task.cancel()
        except OSError:
            pass
        finally:
            if counted:
                self.upstreams -= 1
            for item in (writer, upstream):
                if item is not None:
                    self._open.discard(item)
                    with contextlib.suppress(Exception):
                        item.close()

    async def _pump(self, reader, writer, *, reply: bool):
        while data := await reader.read(65536):
            await self._resume.wait()
            if reply and self.mode == "lose_replies":
                self.lost_replies += 1
                return
            writer.write(data)
            await writer.drain()

    async def stop(self):
        self.set("refuse")
        self._server.close()


def compile_lease_plane():
    """Once, before any rig starts: Mix processes sharing a build directory
    must not compile at the same time."""
    subprocess.run(
        [shutil.which("mix"), "compile"], cwd=ROOT / "elixir" / "lease_plane",
        env=os.environ | {"MIX_ENV": MIX_ENV}, stdout=subprocess.DEVNULL, check=True,
    )


def fields(body) -> dict:
    """The reply as an object. A failing server may send text or nothing."""
    return body if isinstance(body, dict) else {}


def call(
    method: str,
    url: str,
    body=None,
    token: str | None = None,
    timeout: float = 10.0,
    headers: dict[str, str] | None = None,
):
    """Returns (status, decoded body); raises OSError when there is no reply."""
    request = urllib.request.Request(url, method=method)
    if token:
        request.add_header("Authorization", f"Bearer {token}")
    for hk, hv in (headers or {}).items():
        request.add_header(hk, hv)
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        request.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(request, data=data, timeout=timeout) as reply:
            status, raw = reply.status, reply.read()
    except urllib.error.HTTPError as error:
        try:
            status, raw = error.code, error.read()
        except http.client.HTTPException as cut_short:
            raise ConnectionError(repr(cut_short)) from cut_short
    except http.client.HTTPException as cut_short:
        # A server killed part-way through its answer has not answered.
        raise ConnectionError(repr(cut_short)) from cut_short
    try:
        return status, json.loads(raw or b"null")
    except ValueError:
        return status, raw.decode(errors="replace")


class Rig:
    def __init__(
        self,
        workdir: Path,
        observe: bool = False,
        *,
        stage2: bool = False,
        handoff_enabled: bool = False,
        deadline_ms: int = 5000,
        grant_ttl_seconds: int = 14400,
    ):
        # Python handles every check-in and the intake is only told of them.
        self.observe = observe
        self.stage2 = stage2
        self.handoff_enabled = handoff_enabled
        self.deadline_ms = deadline_ms
        self.grant_ttl_seconds = grant_ttl_seconds
        _assert_safe_test_db_name(TEST_DB_URL)
        self.dir = workdir
        self.api_token = secrets.token_hex(16)
        self.lease_token = secrets.token_hex(16)
        self.grant_secret = secrets.token_hex(32)
        self.redis_port = free_port()
        self.python_port = free_port()
        self.lease_port = free_port()
        self.db = Proxy(("127.0.0.1", 5432), limit=DB_CONNECTIONS_PER_RIG)
        self.api = Proxy(("127.0.0.1", self.python_port))
        self.procs: dict[str, subprocess.Popen] = {}
        (workdir / "home").mkdir(parents=True)

    def _db_url(self, port: int) -> str:
        return TEST_DB_URL.replace("localhost:5432", f"127.0.0.1:{port}")

    def _spawn(self, name: str, argv: list[str], cwd: Path, env: dict[str, str]):
        base = {key: os.environ[key] for key in ("PATH", "LANG", "TMPDIR") if key in os.environ}
        log = (self.dir / f"{name}.log").open("ab")
        self.procs[name] = subprocess.Popen(
            argv, cwd=cwd, env=base | env, stdin=subprocess.DEVNULL,
            stdout=log, stderr=log, start_new_session=True,
        )

    def start_redis(self):
        self._spawn(
            "redis",
            [shutil.which("redis-server"), "--port", str(self.redis_port), "--bind", "127.0.0.1",
             "--save", "", "--appendonly", "no", "--dir", str(self.dir)],
            self.dir, {},
        )

    def start_python(self):
        url = self._db_url(self.db.port)
        assert "governance_test" in url and f":{self.db.port}/" in url
        self._spawn(
            "python",
            [sys.executable, "src/mcp_server.py", "--port", str(self.python_port), "--host", "127.0.0.1"],
            ROOT,
            {
                # A home of its own: the server reads ~/.env.mcp, which names
                # the live database.
                "HOME": str(self.dir / "home"),
                "DB_POSTGRES_URL": url,
                "DB_POSTGRES_MIN_CONN": "1",
                "DB_POSTGRES_MAX_CONN": "6",
                "REDIS_URL": f"redis://127.0.0.1:{self.redis_port}/0",
                "UNITARES_HTTP_API_TOKEN": self.api_token,
                "UNITARES_SERVER_PID_FILE": str(self.dir / "server.pid"),
                "UNITARES_SERVER_LOCK_FILE": str(self.dir / "server.lock"),
                "UNITARES_LEASE_PLANE_URL": "http://127.0.0.1:9",
                "LEASE_PLANE_BASE_URL": "http://127.0.0.1:9",
                "HF_HUB_OFFLINE": "1",
                "TRANSFORMERS_OFFLINE": "1",
            } | ({
                "UNITARES_CHECKIN_INTAKE_NOTICES": "1",
                "LEASE_PLANE_BASE_URL": f"http://127.0.0.1:{self.lease_port}",
                "LEASE_PLANE_BEARER_TOKEN": self.lease_token,
            } if self.observe else {}) | ({
                "UNITARES_CHECKIN_INTAKE_HANDOFF": "1" if self.handoff_enabled else "0",
                "UNITARES_CHECKIN_INTAKE_DEADLINE_MS": str(self.deadline_ms),
                "UNITARES_CHECKIN_INTAKE_GRANT_TTL_SECONDS": str(self.grant_ttl_seconds),
                "UNITARES_CHECKIN_DELIVERY_GRANT_SECRET": self.grant_secret,
                "LEASE_PLANE_BASE_URL": f"http://127.0.0.1:{self.lease_port}",
                "LEASE_PLANE_BEARER_TOKEN": self.lease_token,
            } if self.stage2 else {}),
        )

    def start_lease_plane(self):
        url = self._db_url(self.db.port)
        assert "governance_test" in url and f":{self.db.port}/" in url
        self._spawn(
            "lease",
            [shutil.which("mix"), "run", "--no-compile", "--no-halt"],
            ROOT / "elixir" / "lease_plane",
            {
                "HOME": os.environ["HOME"],
                "MIX_ENV": MIX_ENV,
                "UNITARES_LEASE_PLANE_DATABASE_URL": url,
                "LEASE_PLANE_DB_POOL_SIZE": "2",
                "UNITARES_LEASE_PLANE_HTTP_PORT": str(self.lease_port),
                "LEASE_PLANE_BEARER_TOKEN": self.lease_token,
                "UNITARES_GOVERNANCE_URL": f"http://127.0.0.1:{self.api.port}",
                "UNITARES_HTTP_API_TOKEN": self.api_token,
                "UNITARES_CHECKIN_INTAKE": "observe" if self.observe else "1",
                "UNITARES_CHECKIN_INTAKE_DIR": str(self.dir / "journal"),
            },
        )

    async def kill(self, name: str, sig=signal.SIGKILL):
        # In a thread: the proxies of every drill share this event loop, and
        # waiting for a process on it would stall them all.
        proc = self.procs.pop(name, None)
        if proc is not None:
            await asyncio.to_thread(self._kill, proc, sig)

    @staticmethod
    def _kill(proc: subprocess.Popen, sig):
        # macOS answers EPERM for a group whose members have all exited.
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(proc.pid, sig)
        try:
            proc.wait(timeout=20)
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.wait(timeout=20)

    async def wait_for(self, what: str, check, timeout: float = 120.0):
        deadline = time.monotonic() + timeout
        last = None
        while time.monotonic() < deadline:
            try:
                last = await asyncio.to_thread(check)
                if last:
                    return last
            except (OSError, ValueError) as error:
                last = error
            await asyncio.sleep(0.25)
        raise TimeoutError(f"{what} not ready after {timeout:.0f}s (last: {last!r}); logs in {self.dir}")

    def python_health(self):
        status, body = call("GET", f"http://127.0.0.1:{self.python_port}/health", timeout=3)
        return status == 200 and fields(body).get("database", {}).get("status") == "connected"

    def intake_ready(self):
        return self.intake()["state"] == ("observing" if self.observe else "running")

    def intake(self):
        _, body = call("GET", f"http://127.0.0.1:{self.lease_port}/v1/health", token=self.lease_token, timeout=5)
        if "checkin_intake" not in fields(body):
            raise ValueError(f"no intake state in {body!r:.200}")
        return body["checkin_intake"]

    def tool(
        self,
        name: str,
        arguments: dict,
        timeout: float = 70.0,
        headers: dict[str, str] | None = None,
    ):
        _, body = call(
            "POST", f"http://127.0.0.1:{self.python_port}/v1/tools/call",
            {"name": name, "arguments": arguments}, token=self.api_token, timeout=timeout,
            headers=headers,
        )
        return fields(body).get("result")

    def submit(self, queue_key: str, arguments: dict, timeout: float = 10.0):
        return call(
            "POST", f"http://127.0.0.1:{self.lease_port}/v1/checkin-intake/submit",
            {"queue_key": queue_key, "arguments": arguments}, token=self.lease_token, timeout=timeout,
        )

    def drain(self, timeout: float = 15.0):
        return call(
            "POST", f"http://127.0.0.1:{self.lease_port}/v1/checkin-intake/drain",
            {}, token=self.lease_token, timeout=timeout,
        )

    def export(self, query: str = "", timeout: float = 15.0):
        suffix = f"?{query}" if query else ""
        return call(
            "GET", f"http://127.0.0.1:{self.lease_port}/v1/checkin-intake/export{suffix}",
            token=self.lease_token, timeout=timeout,
        )

    def substrate_claims_warmed(self) -> bool:
        log = self.dir / "python.log"
        if not log.exists():
            return False
        text = log.read_text(errors="replace")
        return "substrate-claimed identities loaded" in text

    async def start(self):
        await self.db.start()
        await self.api.start()
        self.start_redis()
        self.start_python()
        self.start_lease_plane()
        await self.wait_for("python server", self.python_health)
        await self.wait_for("intake", self.intake_ready)
        if self.stage2:
            await self.wait_for("substrate claims warmup", self.substrate_claims_warmed, timeout=30.0)

    async def stop(self):
        self.db.set("pass")
        for name in list(self.procs):
            await self.kill(name, signal.SIGTERM)
        await self.db.stop()
        await self.api.stop()
