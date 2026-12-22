#!/usr/bin/env python3
"""Run the real UNITARES clients against a running server.

Each client reads check-in replies with its own code, so a reply shape that the
server's own tests accept can still break a client. That happened: the Hermes
plugin took a check-in recorded without a score for a failure and stopped
reporting after three turns. This runs, against a live server:

1. The Hermes plugin's own hooks, for five turns. The server must accept all
   five, and the plugin must log no failure: it hides errors from Hermes, so a
   reply it misread shows up only in its log.
2. UNITARES Resident on the SDK, for two cycles, plus its ``doctor`` check. Both
   check-ins must arrive as assessed when the server scores them, and as
   recorded without a verdict when it does not.

Run it in an environment that has ``unitares-sdk`` and ``unitares-resident``.
The Hermes plugin is a source folder, because its catalog installs a commit.
Several folders can be given, to cover the published version and the next one.

    python scripts/ci/client_release_check.py --url http://127.0.0.1:8767/mcp/ \\
        --scores on --hermes published/src --hermes next/src
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from typing import Any

TURNS = 5
CLIENT_TIMEOUT_S = 120


def hermes(url: str) -> None:
    """The plugin's turn hooks as Hermes calls them; the plugin is on PYTHONPATH."""
    os.environ["UNITARES_MCP_URL"] = url
    import unitares_host_adapter
    from unitares_host_adapter.bindings import hermes as binding

    adapter = binding._build_default_adapter()
    call_tool = adapter._transport.call_tool
    accepted: list[str] = []

    async def counted(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        reply = await call_tool(name, arguments)
        if name == "sync_state" and reply.get("success") is True:
            accepted.append(name)
        return reply

    adapter._transport.call_tool = counted

    class Context:
        def __init__(self) -> None:
            self.hooks: dict[str, Any] = {}

        def register_hook(self, name: str, hook: Any) -> None:
            self.hooks[name] = hook

    problems: list[str] = []

    class Problems(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            problems.append(record.getMessage())

    logging.getLogger("unitares_host_adapter").addHandler(Problems(logging.WARNING))
    context = Context()
    binding.register(context, adapter=adapter)
    session = {"session_id": "client-release-check", "model": "check", "platform": "ci"}
    context.hooks["pre_llm_call"](**session)
    for _ in range(TURNS):
        context.hooks["post_llm_call"](assistant_response="done", **session)
    version = unitares_host_adapter.__version__
    if len(accepted) != TURNS or problems:
        raise SystemExit("\n  ".join([f"Hermes plugin {version}: {len(accepted)} of {TURNS} turns recorded", *problems]))
    print(f"Hermes plugin {version}: {TURNS} of {TURNS} turns recorded")


def resident(url: str, scores: bool) -> None:
    from importlib.metadata import version

    from unitares_sdk.client import GovernanceClient

    from unitares_resident.cli import run_live_doctor
    from unitares_resident.config import ResidentConfig
    from unitares_resident.runtime import ResidentAgent, ResidentTurn

    config = ResidentConfig(name="client-release-check", mcp_url=url)
    report = asyncio.run(run_live_doctor(config))
    if report["status"] != "ok":
        raise SystemExit(f"Resident doctor: {json.dumps(report['checks'])}")

    class Backend:
        async def next_turn(self) -> ResidentTurn:
            return ResidentTurn(summary="client release check", complexity=0.2, confidence=0.8)

    heard: list[str] = []
    checkin = GovernanceClient.checkin

    async def noted(self: Any, *args: Any, **kwargs: Any) -> Any:
        result = await checkin(self, *args, **kwargs)
        heard.append(type(result).__name__)
        return result

    GovernanceClient.checkin = noted
    os.environ["UNITARES_FIRST_RUN"] = "1"  # A new agent: there is no saved identity.
    agent = ResidentAgent(config, Backend())
    for _ in range(2):
        asyncio.run(agent.run_once())
    if heard != ["CheckinResult" if scores else "CheckinRecorded"] * 2:
        raise SystemExit(f"Resident: heard {heard} from a server with scores {'on' if scores else 'off'}")
    print(f"Resident {version('unitares-resident')} on SDK {version('unitares-sdk')}: heard {heard}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--url", required=True)
    parser.add_argument("--scores", choices=("on", "off"), required=True)
    parser.add_argument("--hermes", action="append", default=[], type=Path, metavar="SRC")
    parser.add_argument("--client", choices=("hermes", "resident"), help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.client == "hermes":
        hermes(args.url)
        return 0
    if args.client == "resident":
        resident(args.url, args.scores == "on")
        return 0

    failed = False
    for client, source in [*(("hermes", path) for path in args.hermes), ("resident", None)]:
        # Its own process and home, so no client sees another's saved identity.
        with tempfile.TemporaryDirectory() as home:
            env = {name: value for name, value in os.environ.items() if not name.startswith(("UNITARES_", "XDG_", "PYTHONPATH"))}
            env.update(HOME=home, HERMES_HOME=home)
            if source:
                env["PYTHONPATH"] = str(source.resolve(strict=True))
            command = [sys.executable, __file__, "--client", client, "--url", args.url, "--scores", args.scores]
            failed |= subprocess.run(command, env=env, cwd=home, timeout=CLIENT_TIMEOUT_S).returncode != 0
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())
