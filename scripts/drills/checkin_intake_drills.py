#!/usr/bin/env python3
"""Stage 0 drills for the check-in intake.

Exit checks 1 to 4 of docs/proposals/active/checkin-intake-on-beam-v0.md,
against a real Python server, lease plane, Redis and the `governance_test`
database. This script is the load generator and holds the ground truth: which
identity sent which report, and in what order the intake stored them. The
verdict compares that with the checkpoint ledger, read directly.

    python3 scripts/drills/checkin_intake_drills.py            # all drills
    python3 scripts/drills/checkin_intake_drills.py db_cut ... # some
    python3 scripts/drills/checkin_intake_drills.py --direct db_cut

`--direct` is the control: the same fault, with each report sent once and
straight to the Python server. It passes no judgement and counts what the
caller was told and what the ledger holds.

Rows it writes stay in `governance_test`, under identities named
`intake-drill-*`; the test suite truncates those tables itself.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import shutil
import sys
import tempfile
import time
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from checkin_intake_rig import DB_CONNECTIONS_PER_RIG, Rig, compile_lease_plane  # noqa: E402  (also puts the repo root on sys.path)

import asyncpg  # noqa: E402

from tests.test_db_utils import TEST_DB_URL, test_db_lock  # noqa: E402

REPO = Path(__file__).resolve().parents[2]
AGENTS = 4
# Test runs elsewhere wait 180 s for the database lock this script holds.
SETTLE_TIMEOUT_S = 120


@dataclass
class Sent:
    text: str
    agent: str
    acked: bool = False
    ordinal: int | None = None
    intake_id: str | None = None
    refused: str | None = None
    sends: int = 0


@dataclass
class Load:
    rig: Rig
    run: str
    sessions: dict[str, list[str]] = field(default_factory=dict)
    sent: list[Sent] = field(default_factory=list)
    latencies: list[float] = field(default_factory=list)
    direct: bool = False

    async def onboard(self, count: int = AGENTS):
        for n in range(count):
            reply = await asyncio.to_thread(
                self.rig.tool, "start_session", {"force_new": True, "name": f"intake-drill-{self.run}-{n}"},
            )
            self.sessions[reply["agent_uuid"]] = [reply["client_session_id"]]

    async def send(self, agent: str, *, keyed: bool = True, proof: dict | None = None, patience: float = 90.0):
        """Send one report. A keyed report is sent again with the same key
        until it is acknowledged, as a caller that lost its answer would."""
        item = Sent(text=f"drill {self.run} report {len(self.sent)}", agent=agent)
        self.sent.append(item)
        arguments = {
            "response_text": item.text, "complexity": 0.3,
            **(proof or {"client_session_id": self.sessions[agent][0]}),
        }
        if keyed:
            arguments["idempotency_key"] = item.text.replace(" ", "-")
        if self.direct:
            item.sends = 1
            try:
                reply = await asyncio.to_thread(self.rig.tool, "process_agent_update", arguments)
            except (OSError, ValueError):
                reply = None
            checkpoint = reply.get("checkpoint") if isinstance(reply, dict) else None
            item.acked = isinstance(checkpoint, dict) and checkpoint.get("status") == "accepted"
            return item
        deadline = time.monotonic() + patience
        while time.monotonic() < deadline:
            item.sends += 1
            started = time.monotonic()
            try:
                status, body = await asyncio.to_thread(self.rig.submit, agent, arguments)
            except OSError:
                status, body = None, {}
            if status == 202 and isinstance(body, dict):
                item.acked, item.ordinal, item.intake_id = True, body["ordinal"], body["intake_id"]
                self.latencies.append(time.monotonic() - started)
                return item
            if status is not None and status < 500:
                item.refused = str(body)
                return item
            if not keyed:
                return item
            await asyncio.sleep(0.3)
        return item

    async def stream(self, seconds: float, *, interval: float = 0.25, keyed: bool = True):
        """Every agent sends one report after another, all agents at once."""
        async def one(agent):
            end = time.monotonic() + seconds
            while time.monotonic() < end:
                await self.send(agent, keyed=keyed)
                await asyncio.sleep(interval)

        await asyncio.gather(*(one(agent) for agent in self.sessions))


# ── Drills ───────────────────────────────────────────────────────────────


async def baseline(load: Load):
    await load.stream(5)
    await load.stream(3, keyed=False)


async def db_stall(load: Load):
    """The database stops answering for 20 s with connections held open."""
    stream = asyncio.create_task(load.stream(28))
    await asyncio.sleep(4)
    load.rig.db.set("stall")
    await asyncio.sleep(20)
    load.rig.db.set("pass")
    await stream


async def db_cut(load: Load):
    """Every database connection is dropped, and new ones refused, for 12 s."""
    stream = asyncio.create_task(load.stream(20))
    await asyncio.sleep(4)
    load.rig.db.set("refuse")
    await asyncio.sleep(12)
    load.rig.db.set("pass")
    await stream


async def python_killed(load: Load):
    """The Python server is killed while it handles check-ins, and restarted."""
    stream = asyncio.create_task(load.stream(16, interval=0.1))
    await asyncio.sleep(4)
    await load.rig.kill("python")
    await asyncio.sleep(3)
    load.rig.start_python()
    await stream
    await load.rig.wait_for("python server", load.rig.python_health)


async def intake_killed(load: Load):
    """The Elixir node is killed three times while reports arrive."""
    stream = asyncio.create_task(load.stream(24, interval=0.1))
    for _ in range(3):
        await asyncio.sleep(3)
        await load.rig.kill("lease")
        load.rig.start_lease_plane()
        await load.rig.wait_for("intake", lambda: load.rig.intake()["state"] == "running")
    await stream


async def reply_lost(load: Load):
    """Python answers, and the answer never reaches the intake, for 6 s."""
    stream = asyncio.create_task(load.stream(12))
    await asyncio.sleep(3)
    load.rig.api.set("lose_replies")
    await asyncio.sleep(6)
    load.rig.api.set("pass")
    await stream
    if load.rig.api.lost_replies == 0:
        raise AssertionError("the drill lost no reply, so it tested nothing")


async def caller_retry(load: Load):
    """Callers send settled reports again with their own key, and two reports
    at once under one key."""
    agent = next(iter(load.sessions))
    first = [await load.send(agent) for _ in range(5)]
    await settled(load.rig)
    for item in first:
        arguments = {
            "response_text": item.text, "complexity": 0.3,
            "client_session_id": load.sessions[agent][0],
            "idempotency_key": item.text.replace(" ", "-"),
        }
        again = await asyncio.gather(*(asyncio.to_thread(load.rig.submit, agent, arguments) for _ in range(2)))
        assert {status for status, _ in again} == {202}, again


async def two_sessions(load: Load):
    """One identity's reports arrive with two different proofs in turn: its
    session id, and its continuity token, as after a rebind."""
    reply = await asyncio.to_thread(
        load.rig.tool, "start_session", {"force_new": True, "name": f"intake-drill-{load.run}-token"},
    )
    agent = reply["agent_uuid"]
    load.sessions[agent] = [reply["client_session_id"]]
    token = {"continuity_token": reply["rebind"]["continuity_token"]}
    for n in range(12):
        await load.send(agent, proof=token if n % 2 else None)


async def expired_session(load: Load):
    """A report arrives under a session the server does not know, with good
    reports of the same agent behind it. It is parked in minutes, not held
    in front of them, and is recorded once sent again under a good session."""
    agent = next(iter(load.sessions))
    stale = await load.send(agent, proof={"client_session_id": f"agent-{load.run}-unknown"})
    behind = [await load.send(agent) for _ in range(3)]
    if not (stale.acked and all(item.acked for item in behind)):
        raise AssertionError("the intake did not store every report")

    def parked():
        state = load.rig.intake()
        if state.get("receipt_lookup") == "not_supported":
            raise AssertionError("this drill needs a server that declares receipt_only")
        journal = state.get("journal")
        return journal and journal["parked"] == 1 and journal["pending"] == 0

    await load.rig.wait_for("the report to be parked and the queue to move on", parked, 150)
    status, body = await asyncio.to_thread(load.rig.submit, agent, {
        "response_text": stale.text, "complexity": 0.3,
        "client_session_id": load.sessions[agent][0],
        "idempotency_key": stale.text.replace(" ", "-"),
    })
    if status != 202 or not body.get("resubmitted"):
        raise AssertionError(f"the parked report was not taken up again: {status} {body}")
    stale.ordinal = body["ordinal"]


DRILLS = {fn.__name__: fn for fn in (
    baseline, db_stall, db_cut, python_killed, intake_killed, reply_lost, caller_retry, two_sessions,
    expired_session,
)}

# Drills whose fault also reaches a caller that posts straight to Python.
DIRECT = ["baseline", "db_stall", "db_cut", "python_killed"]


def default_drills(schemas: Path = REPO / "src/mcp_handlers/schemas/core.py") -> list[str]:
    """Every drill the server in this checkout can take: `expired_session`
    needs the receipt lookup."""
    if "receipt_only: bool" in schemas.read_text():
        return list(DRILLS)
    print("not run: expired_session (this server does not declare receipt_only)", file=sys.stderr)
    return [name for name in DRILLS if name != "expired_session"]


# ── Verdict ──────────────────────────────────────────────────────────────


async def settled(rig: Rig, timeout: float = SETTLE_TIMEOUT_S) -> dict:
    def check():
        state = rig.intake()
        journal = state.get("journal")
        # "degraded" is a part that did not answer in time: ask again.
        ready = journal and state.get("forwarder") and journal["pending"] == 0
        return state if ready else None

    return await rig.wait_for("every stored report to settle", check, timeout)


async def verdict(load: Load, status: dict) -> dict:
    conn = await asyncpg.connect(TEST_DB_URL)
    try:
        rows = await conn.fetch(
            """SELECT i.agent_id, c.seq, c.report_excerpt, d.status AS assessment
               FROM core.checkpoints c JOIN core.identities i USING (identity_id)
               LEFT JOIN assessment.checkpoint_deliveries d USING (checkpoint_id)
               WHERE c.report_excerpt LIKE $1 ORDER BY i.agent_id, c.seq""",
            f"drill {load.run} report %",
        )
    finally:
        await conn.close()
    ledger = defaultdict(list)
    for row in rows:
        ledger[row["report_excerpt"]].append(row)

    problems = []
    acked = [item for item in load.sent if item.acked]
    for item in load.sent:
        found = ledger.get(item.text, [])
        if item.acked and not found:
            problems.append(f"lost: {item.text}")
        if len(found) > 1:
            problems.append(f"duplicate: {item.text} has {len(found)} checkpoints")
        problems += [
            f"misattributed: {item.text} belongs to {item.agent}, recorded for {row['agent_id']}"
            for row in found if row["agent_id"] != item.agent
        ]
        if item.refused:
            problems.append(f"refused at submit: {item.text}: {item.refused}")
        elif not item.acked:
            problems.append(f"never acknowledged: {item.text} after {item.sends} sends")
    unknown = set(ledger) - {item.text for item in load.sent}
    problems += [f"never sent: {text}" for text in sorted(unknown)]
    if not load.sent:
        problems.append("nothing was sent")
    ordinal = {item.text: item.ordinal for item in acked}
    by_agent = defaultdict(list)
    for row in rows:
        if ordinal.get(row["report_excerpt"]) is not None:
            by_agent[row["agent_id"]].append((row["seq"], ordinal[row["report_excerpt"]], row["report_excerpt"]))
    for agent, entries in by_agent.items():
        order = [arrival for _, arrival, _ in sorted(entries)]
        if order != sorted(order):
            problems.append(f"out of order for {agent}: {order}")
    if status["journal"]["parked"]:
        problems.append(f"{status['journal']['parked']} parked")
    if status["forwarder"]["settled"].get("refused"):
        problems.append(f"{status['forwarder']['settled']['refused']} refused")
    if status["state"] != "running":
        problems.append(f"intake is {status['state']}")
    latencies = sorted(load.latencies)
    return {
        "sent": len(load.sent), "acknowledged": len(acked), "checkpoints": len(rows),
        "resent": sum(item.sends > 1 for item in load.sent),
        "assessment": dict(Counter(row["assessment"] or "none" for row in rows)),
        "settled_since_start": status["forwarder"]["settled"],
        "ack_ms": {
            "p50": round(latencies[len(latencies) // 2] * 1000, 1),
            "max": round(latencies[-1] * 1000, 1),
        } if latencies else None,
        "problems": problems,
    }


async def control_counts(load: Load) -> dict:
    conn = await asyncpg.connect(TEST_DB_URL)
    try:
        held = {row[0] for row in await conn.fetch(
            "SELECT report_excerpt FROM core.checkpoints WHERE report_excerpt LIKE $1",
            f"drill {load.run} report %",
        )}
    finally:
        await conn.close()
    return {
        "sent": len(load.sent), "caller_got_receipt": sum(item.acked for item in load.sent),
        "recorded": sum(item.text in held for item in load.sent),
        "never_recorded": sum(item.text not in held for item in load.sent),
        "problems": [],
    }


async def run_drill(name: str, gate: asyncio.Semaphore, base: Path, direct: bool = False) -> dict:
    async with gate:
        started = time.monotonic()
        rig = Rig(base / name)
        load = Load(rig, run=f"{base.name.rsplit('-', 1)[-1]}-{name}", direct=direct)
        try:
            await rig.start()
            await load.onboard()
            await DRILLS[name](load)
            injected = time.monotonic()
            if direct:
                result = await control_counts(load)
            else:
                result = await verdict(load, await settled(rig))
            result["db_connections_peak"] = rig.db.peak
            result["drain_s"] = round(time.monotonic() - injected, 1)
        except Exception as error:
            result = {"problems": [f"drill did not finish: {type(error).__name__}: {error}"]}
            try:
                result["intake"] = await asyncio.to_thread(rig.intake)
            except Exception:
                pass
        finally:
            await rig.stop()
        result = {"drill": name + (" (direct)" if direct else ""), "pass": not result["problems"], "seconds": round(time.monotonic() - started, 1)} | result
        print(json.dumps(result), flush=True)
        return result


async def require_headroom(parallel: int):
    """Refuse to start if the drills could crowd out the live system."""
    conn = await asyncpg.connect(TEST_DB_URL)
    try:
        free = await conn.fetchval(
            """SELECT current_setting('max_connections')::int
                    - (SELECT count(*) FROM pg_stat_activity)""",
        )
    finally:
        await conn.close()
    need = parallel * (DB_CONNECTIONS_PER_RIG + 1)
    if free - need < 25:
        raise SystemExit(f"{free} database connections are free and {need} may be needed; lower --parallel")


async def main(names: list[str], parallel: int, base: Path, direct: bool) -> bool:
    await require_headroom(parallel)
    await asyncio.to_thread(compile_lease_plane)
    gate = asyncio.Semaphore(parallel)
    results = await asyncio.gather(*(run_drill(name, gate, base, direct) for name in names))
    return all(result["pass"] for result in results)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("drills", nargs="*", metavar="drill", help=", ".join(DRILLS))
    parser.add_argument("--parallel", type=int, default=3)
    parser.add_argument("--keep", action="store_true", help="keep the logs of a passing run")
    parser.add_argument("--direct", action="store_true", help="control: send once, straight to Python")
    options = parser.parse_args()
    if unknown := set(options.drills) - set(DRILLS):
        parser.error(f"unknown drill: {', '.join(sorted(unknown))}")
    if options.direct:
        if no_control := set(options.drills) - set(DIRECT):
            parser.error(f"no direct form, because they act on the intake: {', '.join(sorted(no_control))}")
    names = options.drills or (DIRECT if options.direct else default_drills())
    workdir = Path(tempfile.mkdtemp(prefix="intake-drill-"))
    print(f"logs: {workdir}", flush=True)
    # Held throughout: a test run elsewhere truncates these tables.
    with test_db_lock(timeout_s=900):
        passed = asyncio.run(main(names, options.parallel, workdir, options.direct))
    if passed and not options.keep:
        shutil.rmtree(workdir)
    sys.exit(0 if passed else 1)
