#!/usr/bin/env python3
"""Stage 0 and 1 drills for the check-in intake.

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

`--observe` drills stage 1: reports go straight to the Python server, which
tells the intake about each. The verdict compares what the intake recorded
with what was sent and with the ledger.

`--stage2` drills stage 2 end-to-end: callers send check-ins straight to the
Python server with `UNITARES_CHECKIN_INTAKE_HANDOFF=1`, which mints an opaque
signed delivery grant, hands off to BEAM before the first DB wait, returns
the real reply within the 5 s deadline or an explicit §4.5 `accepted_pending`
receipt after durable BEAM sync, and enforces live PG re-validation at delivery.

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
    idempotency_key: str | None = None
    accepted_pending: bool = False
    direct_accepted: bool = False
    reply: dict | None = None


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
            item.idempotency_key = arguments.get("idempotency_key")
            started = time.monotonic()
            try:
                reply = await asyncio.to_thread(self.rig.tool, "process_agent_update", arguments)
            except (OSError, ValueError):
                reply = None
            item.reply = reply if isinstance(reply, dict) else None
            self.latencies.append(time.monotonic() - started)
            if isinstance(reply, dict) and reply.get("status") == "accepted_pending":
                item.acked = True
                item.accepted_pending = True
                item.intake_id = reply.get("intake_id")
                item.idempotency_key = reply.get("idempotency_key") or item.idempotency_key
                return item
            checkpoint = reply.get("checkpoint") if isinstance(reply, dict) else None
            if isinstance(checkpoint, dict) and checkpoint.get("status") == "accepted":
                item.acked = True
                item.direct_accepted = True
            elif isinstance(reply, dict) and (reply.get("error_code") or reply.get("refused")):
                item.refused = str(reply.get("error_code") or reply.get("status") or reply)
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
    # So that the new server has handled some, however long it took to start.
    await load.stream(2)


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

async def intake_down(load: Load):
    """The Elixir node is gone for 6 s while Python handles check-ins."""
    stream = asyncio.create_task(load.stream(16, interval=0.1))
    await asyncio.sleep(3)
    await load.rig.kill("lease")
    await asyncio.sleep(6)
    load.rig.start_lease_plane()
    await load.rig.wait_for("intake", load.rig.intake_ready)
    await stream
    # At least one notice after the restart carries the count of those lost.
    await load.stream(2)


# Drills whose fault also reaches a caller that posts straight to Python.
DIRECT = ["baseline", "db_stall", "db_cut", "python_killed"]
OBSERVE = {name: DRILLS[name] for name in DIRECT} | {"intake_down": intake_down}


# ── Stage 2 End-to-End Fault Drills ──────────────────────────────────────


def _check_pending_receipt_contract(reply: dict) -> list[str]:
    problems = []
    if reply.get("status") != "accepted_pending":
        problems.append(f"expected status=accepted_pending, got {reply.get('status')!r}")
    for key in ("intake_id", "idempotency_key", "received_at"):
        if not isinstance(reply.get(key), str) or not reply[key]:
            problems.append(f"missing {key} in accepted_pending receipt")
    if reply.get("stored") is not True:
        problems.append("accepted_pending missing stored=true")
    if reply.get("accepted_by_server") != "not_yet_known":
        problems.append(f"unexpected accepted_by_server={reply.get('accepted_by_server')!r}")
    for null_field in ("verdict", "risk_score", "prediction_id"):
        if reply.get(null_field) is not None:
            problems.append(f"accepted_pending must have {null_field}=null")
    notices = reply.get("receipt_notices")
    if not isinstance(notices, list) or len(notices) != 3:
        problems.append(f"expected 3 §4.5 receipt_notices, got {notices!r}")
    return problems


async def _stage2_ledger_rows(run: str) -> list[asyncpg.Record]:
    conn = await asyncpg.connect(TEST_DB_URL)
    try:
        return await conn.fetch(
            """SELECT i.agent_id, c.seq, c.report_excerpt, d.status AS assessment
               FROM core.checkpoints c JOIN core.identities i USING (identity_id)
               LEFT JOIN assessment.checkpoint_deliveries d USING (checkpoint_id)
               WHERE c.report_excerpt LIKE $1 ORDER BY i.agent_id, c.seq""",
            f"drill {run} report %",
        )
    finally:
        await conn.close()


def _check_stage2_ledger_integrity(load: Load, rows: list[asyncpg.Record]) -> list[str]:
    problems = []
    ledger = defaultdict(list)
    for row in rows:
        ledger[row["report_excerpt"]].append(row)

    for item in load.sent:
        found = ledger.get(item.text, [])
        if item.acked and not found:
            problems.append(f"lost: {item.text}")
        if len(found) > 1:
            problems.append(f"duplicate: {item.text} has {len(found)} checkpoints")
        for row in found:
            if row["agent_id"] != item.agent:
                problems.append(
                    f"misattributed: {item.text} belongs to {item.agent}, recorded for {row['agent_id']}"
                )
        if item.refused:
            problems.append(f"unexpected refusal for {item.text}: {item.refused}")
        elif not item.acked:
            problems.append(f"never acknowledged: {item.text}")

    unknown = set(ledger) - {item.text for item in load.sent}
    problems += [f"never sent: {text}" for text in sorted(unknown)]
    if not load.sent:
        problems.append("nothing was sent")

    # Verify per-agent FIFO order against submission sequence.
    send_index = {item.text: idx for idx, item in enumerate(load.sent)}
    by_agent = defaultdict(list)
    for row in rows:
        if row["report_excerpt"] in send_index:
            by_agent[row["agent_id"]].append((row["seq"], send_index[row["report_excerpt"]]))
    for agent, entries in by_agent.items():
        order = [idx for _, idx in sorted(entries)]
        if order != sorted(order):
            problems.append(f"out of order for {agent}: {order}")
    return problems


async def stage2_baseline(base: Path) -> dict:
    """Fast path finishes < 5 s with full assessment reply via BEAM hand-off."""
    rig = Rig(base / "stage2_baseline", stage2=True, handoff_enabled=True, deadline_ms=5000)
    load = Load(rig, run=f"{base.name.rsplit('-', 1)[-1]}-s2base", direct=True)
    try:
        await rig.start()
        await load.onboard(count=2)
        await load.stream(4.0, interval=0.25, keyed=True)
        status = await settled(rig)
        rows = await _stage2_ledger_rows(load.run)
        problems = _check_stage2_ledger_integrity(load, rows)
        for item in load.sent:
            if item.accepted_pending:
                problems.append(f"baseline unexpectedly timed out to accepted_pending: {item.text}")
            elif item.reply is not None:
                if item.reply.get("late") is not False:
                    problems.append(f"baseline expected late=False, got {item.reply.get('late')!r}")
                if not item.reply.get("received_at"):
                    problems.append(f"baseline missing received_at on {item.text}")
        delivered_count = status["forwarder"]["settled"].get("delivered", 0)
        if delivered_count < len(load.sent):
            problems.append(f"expected BEAM delivered >= {len(load.sent)}, got {delivered_count}")
        if status["journal"]["parked"]:
            problems.append(f"{status['journal']['parked']} parked")

        # Verify caller transport provenance headers survive the BEAM hop into core.agent_state.
        prov_agent = next(iter(load.sessions))
        prov_key = f"s2-prov-{load.run}"
        prov_reply = await asyncio.to_thread(
            rig.tool,
            "process_agent_update",
            {
                "client_session_id": load.sessions[prov_agent][0],
                "idempotency_key": prov_key,
                "response_text": f"drill {load.run} provenance probe",
                "complexity": 0.3,
            },
            headers={
                "X-Unitares-Model": "drill-caller-model-v1",
                "X-Unitares-Model-Provider": "drill-provider",
                "X-Unitares-Harness-Type": "drill-harness",
            },
        )
        prov_ckpt_id = (
            prov_reply.get("checkpoint", {}).get("checkpoint_id")
            if isinstance(prov_reply, dict) and isinstance(prov_reply.get("checkpoint"), dict)
            else None
        )
        provenance_verified = False
        if not prov_ckpt_id:
            problems.append(f"provenance probe did not yield checkpoint_id: {prov_reply!r:.200}")
        else:
            conn = await asyncpg.connect(TEST_DB_URL)
            try:
                raw_sj = await conn.fetchval(
                    "SELECT state_json FROM core.agent_state WHERE checkpoint_id = $1::uuid",
                    prov_ckpt_id,
                )
            finally:
                await conn.close()
            sj = json.loads(raw_sj) if isinstance(raw_sj, str) else (raw_sj or {})
            s22 = sj.get("provenance_context") if isinstance(sj, dict) else None
            rp = s22.get("runtime_provenance") if isinstance(s22, dict) else None
            if (
                isinstance(s22, dict)
                and s22.get("model") == "drill-caller-model-v1"
                and s22.get("model_provider") == "drill-provider"
                and s22.get("harness_type") == "drill-harness"
                and isinstance(rp, dict)
                and rp.get("model", {}).get("exact") is True
            ):
                provenance_verified = True
            else:
                problems.append(f"caller transport provenance lost across BEAM hop: {s22!r:.250}")
        return {
            "sent": len(load.sent),
            "checkpoints": len(rows),
            "beam_delivered": delivered_count,
            "pending_receipts": sum(i.accepted_pending for i in load.sent),
            "provenance_verified": provenance_verified,
            "problems": problems,
        }
    finally:
        await rig.stop()


async def stage2_db_stall(base: Path) -> dict:
    """20 s DB stall -> callers get durable 5 s accepted_pending -> 100% drained late=true."""
    rig = Rig(base / "stage2_db_stall", stage2=True, handoff_enabled=True, deadline_ms=5000)
    load = Load(rig, run=f"{base.name.rsplit('-', 1)[-1]}-s2stall", direct=True)
    try:
        await rig.start()
        await load.onboard(count=2)
        stream = asyncio.create_task(load.stream(25.0, interval=0.5, keyed=True))
        await asyncio.sleep(2.5)
        rig.db.set("stall")
        await asyncio.sleep(20.0)
        rig.db.set("pass")
        await stream
        status = await settled(rig, timeout=120.0)
        rows = await _stage2_ledger_rows(load.run)
        problems = _check_stage2_ledger_integrity(load, rows)
        pending_items = [item for item in load.sent if item.accepted_pending]
        if not pending_items:
            problems.append("no caller received accepted_pending during 20 s DB stall")
        for item in pending_items:
            problems += _check_pending_receipt_contract(item.reply or {})
        # Verify receipt_only polling on pending items reports late=True & intake_delay_ms > 5000.
        late_verified = 0
        for item in pending_items[:5]:
            lookup = await asyncio.to_thread(
                rig.tool,
                "process_agent_update",
                {
                    "client_session_id": load.sessions[item.agent][0],
                    "idempotency_key": item.idempotency_key,
                    "response_text": item.text,
                    "complexity": 0.3,
                    "receipt_only": True,
                },
            )
            ckpt = lookup.get("checkpoint") if isinstance(lookup, dict) else None
            if (
                isinstance(lookup, dict)
                and isinstance(ckpt, dict)
                and ckpt.get("status") == "accepted"
                and lookup.get("late") is True
                and isinstance(lookup.get("intake_delay_ms"), int)
                and lookup["intake_delay_ms"] > 5000
                and lookup.get("received_at")
            ):
                late_verified += 1
            else:
                problems.append(f"late receipt_only lookup check failed for {item.idempotency_key}: {lookup!r:.200}")
        if status["journal"]["parked"]:
            problems.append(f"{status['journal']['parked']} parked")
        return {
            "sent": len(load.sent),
            "pending_receipts": len(pending_items),
            "late_verified": late_verified,
            "checkpoints": len(rows),
            "beam_settled": status["forwarder"]["settled"],
            "problems": problems,
        }
    finally:
        await rig.stop()


async def stage2_db_cut(base: Path) -> dict:
    """12 s DB cut -> durable 5 s accepted_pending -> 100% recorded after recovery."""
    rig = Rig(base / "stage2_db_cut", stage2=True, handoff_enabled=True, deadline_ms=5000)
    load = Load(rig, run=f"{base.name.rsplit('-', 1)[-1]}-s2cut", direct=True)
    try:
        await rig.start()
        await load.onboard(count=2)
        stream = asyncio.create_task(load.stream(17.0, interval=0.5, keyed=True))
        await asyncio.sleep(2.5)
        rig.db.set("refuse")
        await asyncio.sleep(12.0)
        rig.db.set("pass")
        await stream
        status = await settled(rig, timeout=120.0)
        rows = await _stage2_ledger_rows(load.run)
        problems = _check_stage2_ledger_integrity(load, rows)
        pending_items = [item for item in load.sent if item.accepted_pending]
        if not pending_items:
            problems.append("no caller received accepted_pending during 12 s DB cut")
        for item in pending_items:
            problems += _check_pending_receipt_contract(item.reply or {})
        if status["journal"]["parked"]:
            problems.append(f"{status['journal']['parked']} parked")
        return {
            "sent": len(load.sent),
            "pending_receipts": len(pending_items),
            "checkpoints": len(rows),
            "beam_settled": status["forwarder"]["settled"],
            "problems": problems,
        }
    finally:
        await rig.stop()


async def stage2_grant_expired_park(base: Path) -> dict:
    """Short grant TTL expires during outage -> DELIVERY_GRANT_EXPIRED -> parked & redacted in export."""
    rig = Rig(
        base / "stage2_grant_expired_park",
        stage2=True,
        handoff_enabled=True,
        deadline_ms=1000,
        grant_ttl_seconds=2,
    )
    load = Load(rig, run=f"{base.name.rsplit('-', 1)[-1]}-s2exp", direct=True)
    try:
        await rig.start()
        await load.onboard(count=1)
        agent = next(iter(load.sessions))

        # Cut DB so ingress hands off via Redis + BEAM syncs durably, while
        # delivery fails fast until after the 2 s grant expires.
        rig.db.set("refuse")
        item = await load.send(agent, keyed=True)
        problems = []
        if not item.accepted_pending:
            problems.append(f"expected accepted_pending during DB cut, got {item.reply!r:.200}")
        else:
            problems += _check_pending_receipt_contract(item.reply or {})

        # Wait past the 2 s TTL so the grant is definitively expired on delivery.
        await asyncio.sleep(3.5)
        rig.db.set("pass")

        def parked_cleanly():
            st = rig.intake()
            j = st.get("journal")
            return st if j and j["pending"] == 0 and j["parked"] == 1 else None

        await rig.wait_for("expired grant item to park", parked_cleanly, timeout=150.0)
        exp_status, exp_body = await asyncio.to_thread(rig.export, "status=parked")
        if exp_status != 200 or not isinstance(exp_body, dict):
            problems.append(f"export failed: {exp_status} {exp_body!r:.200}")
        else:
            entries = exp_body.get("entries") or []
            if len(entries) != 1:
                problems.append(f"expected 1 parked entry, got {len(entries)}")
            else:
                entry = entries[0]
                if entry.get("reason") != "DELIVERY_GRANT_EXPIRED":
                    problems.append(f"expected reason=DELIVERY_GRANT_EXPIRED, got {entry.get('reason')!r}")
                if entry.get("payload", {}).get("delivery_grant") != "[REDACTED]":
                    problems.append("delivery_grant was not redacted in parked export")
                if "delivery_grant" not in (entry.get("redacted_fields") or []):
                    problems.append(f"delivery_grant missing from redacted_fields: {entry.get('redacted_fields')!r}")
                if "cdg.v1." in json.dumps(entry):
                    problems.append("raw cdg.v1 grant leaked in export JSON")

        rows = await _stage2_ledger_rows(load.run)
        if rows:
            problems.append(f"expired grant must never create a checkpoint, found {len(rows)}")
        return {
            "sent": len(load.sent),
            "parked": 1 if not problems else rig.intake().get("journal", {}).get("parked"),
            "checkpoints": len(rows),
            "problems": problems,
        }
    finally:
        await rig.stop()


async def stage2_paused_mid_outage(base: Path) -> dict:
    """Agent paused in PG while check-in is queued -> live PG re-check refuses it cleanly."""
    rig = Rig(
        base / "stage2_paused_mid_outage",
        stage2=True,
        handoff_enabled=True,
        deadline_ms=1000,
    )
    load = Load(rig, run=f"{base.name.rsplit('-', 1)[-1]}-s2pause", direct=True)
    try:
        await rig.start()
        await load.onboard(count=1)
        agent = next(iter(load.sessions))

        # 1. Warm the agent's in-memory metadata cache as active via a baseline check-in.
        warm = await load.send(agent, keyed=True)
        problems = []
        if warm.accepted_pending:
            await settled(rig, timeout=30.0)
        elif not warm.direct_accepted:
            problems.append(f"warm baseline check-in failed: {warm.reply!r:.200}")

        # 2. Cut DB, queue a check-in with a valid delivery grant -> accepted_pending.
        rig.db.set("refuse")
        queued = await load.send(agent, keyed=True)
        if not queued.accepted_pending:
            problems.append(f"expected accepted_pending during DB cut, got {queued.reply!r:.200}")

        # 3. Pause the agent directly in PG while the check-in is queued in BEAM.
        conn = await asyncpg.connect(TEST_DB_URL)
        try:
            await conn.execute("UPDATE core.agents SET status = 'paused' WHERE id = $1", agent)
        finally:
            await conn.close()

        # 4. Restore DB -> delivery must re-read live PG and refuse with AGENT_PAUSED.
        rig.db.set("pass")

        def parked_paused():
            st = rig.intake()
            j = st.get("journal")
            return st if j and j["pending"] == 0 and j["parked"] == 1 else None

        await rig.wait_for("paused agent item to park", parked_paused, timeout=150.0)
        exp_status, exp_body = await asyncio.to_thread(rig.export, "status=parked")
        if exp_status != 200 or not isinstance(exp_body, dict):
            problems.append(f"export failed: {exp_status} {exp_body!r:.200}")
        else:
            entries = exp_body.get("entries") or []
            if len(entries) != 1 or entries[0].get("reason") != "AGENT_PAUSED":
                problems.append(f"expected 1 parked AGENT_PAUSED entry, got {entries!r:.200}")

        rows = await _stage2_ledger_rows(load.run)
        recorded_texts = {row["report_excerpt"] for row in rows}
        if warm.text not in recorded_texts:
            problems.append("warm baseline checkpoint missing")
        if queued.text in recorded_texts:
            problems.append("paused agent queued check-in was wrongly accepted into ledger!")
        return {
            "sent": len(load.sent),
            "checkpoints": len(rows),
            "parked_reason": (exp_body.get("entries") or [{}])[0].get("reason")
            if isinstance(exp_body, dict)
            else None,
            "problems": problems,
        }
    finally:
        await rig.stop()


async def stage2_uds_excluded(base: Path) -> dict:
    """Substrate-claimed resident bypasses BEAM hand-off onto the direct Python path."""
    rig = Rig(
        base / "stage2_uds_excluded",
        stage2=True,
        handoff_enabled=True,
        deadline_ms=2000,
    )
    load = Load(rig, run=f"{base.name.rsplit('-', 1)[-1]}-s2uds", direct=True)
    enrolled_agent: str | None = None
    try:
        await rig.start()
        await load.onboard(count=1)
        enrolled_agent = next(iter(load.sessions))

        # Enroll this agent in core.substrate_claims and restart Python so
        # load_known_substrate_claims() loads it cleanly on startup.
        conn = await asyncpg.connect(TEST_DB_URL)
        try:
            await conn.execute(
                """INSERT INTO core.substrate_claims
                   (agent_id, expected_launchd_label, expected_executable_path)
                   VALUES ($1, 'com.unitares.drill.resident', '/usr/bin/true')
                   ON CONFLICT (agent_id) DO NOTHING""",
                enrolled_agent,
            )
        finally:
            await conn.close()

        await rig.kill("python")
        # Clear python.log so substrate_claims_warmed detects the restarted server's warmup.
        (rig.dir / "python.log").write_text("")
        rig.start_python()
        await rig.wait_for("python server", rig.python_health)
        await rig.wait_for("substrate claims warmup", rig.substrate_claims_warmed, timeout=30.0)

        item = await load.send(enrolled_agent, keyed=True)
        status = rig.intake()
        problems = []
        if item.accepted_pending:
            problems.append("substrate-claimed resident must never receive accepted_pending")
        if status["journal"]["pending"] != 0 or status["journal"]["parked"] != 0:
            problems.append(f"BEAM journal should be empty, got {status['journal']}")
        if status["forwarder"]["settled"] != {}:
            problems.append(f"BEAM should have 0 hand-offs for substrate resident, got {status['forwarder']['settled']}")
        # Direct path must have handled it and enforced HTTP substrate refusal directly.
        surface = (item.reply or {}).get("surface_context") or {}
        if (item.reply or {}).get("status") != "identity_required" or (
            surface.get("resume_rejected_reason") != "substrate_anchored_uuid_requires_uds"
        ):
            problems.append(f"expected direct substrate refusal, got {item.reply!r:.200}")
        return {
            "beam_settled": status["forwarder"]["settled"],
            "direct_reply_reason": surface.get("resume_rejected_reason"),
            "problems": problems,
        }
    finally:
        try:
            if enrolled_agent:
                conn = await asyncpg.connect(TEST_DB_URL)
                try:
                    await conn.execute(
                        "DELETE FROM core.substrate_claims WHERE agent_id = $1",
                        enrolled_agent,
                    )
                finally:
                    await conn.close()
        finally:
            await rig.stop()


async def stage2_drain_export_shutdown(base: Path) -> dict:
    """Non-empty journal enters drain -> rejects new submits -> exports/drains cleanly -> 0 loss."""
    rig = Rig(
        base / "stage2_drain_export_shutdown",
        stage2=True,
        handoff_enabled=True,
        deadline_ms=1000,
    )
    load = Load(rig, run=f"{base.name.rsplit('-', 1)[-1]}-s2drain", direct=True)
    try:
        await rig.start()
        await load.onboard(count=2)
        agents = list(load.sessions)

        rig.db.set("stall")

        async def _send_two(agent: str):
            first = await load.send(agent, keyed=True)
            second = await load.send(agent, keyed=True)
            return [first, second]

        grouped = await asyncio.gather(_send_two(agents[0]), _send_two(agents[1]))
        held_items = [item for pair in grouped for item in pair]
        problems = []
        if not all(i.accepted_pending for i in held_items):
            problems.append("not all stalled check-ins returned accepted_pending")

        # Enter drain mode while journal is non-empty.
        drain_status, drain_body = await asyncio.to_thread(rig.drain)
        if drain_status != 200 or not isinstance(drain_body, dict) or drain_body.get("state") != "draining":
            problems.append(f"drain failed: {drain_status} {drain_body!r:.200}")

        # New unkeyed / fresh submit must be rejected 503 intake_draining.
        sub_status, sub_body = await asyncio.to_thread(
            rig.submit,
            agents[0],
            {"client_session_id": load.sessions[agents[0]][0], "response_text": "rejected during drain"},
        )
        if (
            sub_status != 503
            or not isinstance(sub_body, dict)
            or sub_body.get("error") != "intake_draining"
            or sub_body.get("queue_has_pending") is not True
        ):
            problems.append(
                f"expected 503 intake_draining (queue_has_pending=True) during drain, got {sub_status} {sub_body!r:.200}"
            )

        # Export held items non-mutating and verify delivery_grant is redacted.
        exp_status, exp_body = await asyncio.to_thread(rig.export, "status=pending")
        if exp_status != 200 or not isinstance(exp_body, dict):
            problems.append(f"export failed during drain: {exp_status} {exp_body!r:.200}")
        else:
            if exp_body.get("total_pending") != len(held_items):
                problems.append(f"expected {len(held_items)} pending in export, got {exp_body.get('total_pending')}")
            for entry in exp_body.get("entries") or []:
                if entry.get("payload", {}).get("delivery_grant") != "[REDACTED]":
                    problems.append("pending export failed to redact delivery_grant")
                if "cdg.v1." in json.dumps(entry):
                    problems.append("raw cdg.v1 grant leaked in pending export")

        # Resume DB -> held items must drain cleanly to 0 pending and 100% ledger persistence.
        rig.db.set("pass")
        status = await settled(rig, timeout=120.0)
        if status.get("state") != "draining" or status["journal"]["parked"] != 0:
            problems.append(f"unexpected post-drain status: {status!r:.200}")
        rows = await _stage2_ledger_rows(load.run)
        problems += _check_stage2_ledger_integrity(load, rows)
        return {
            "sent": len(load.sent),
            "exported_pending": exp_body.get("total_pending") if isinstance(exp_body, dict) else None,
            "checkpoints": len(rows),
            "post_drain_state": status.get("state"),
            "problems": problems,
        }
    finally:
        await rig.stop()


async def stage2_flag_off(base: Path) -> dict:
    """UNITARES_CHECKIN_INTAKE_HANDOFF=0 -> 0 outbound calls to BEAM, normal direct replies."""
    rig = Rig(
        base / "stage2_flag_off",
        stage2=True,
        handoff_enabled=False,
        deadline_ms=5000,
    )
    load = Load(rig, run=f"{base.name.rsplit('-', 1)[-1]}-s2off", direct=True)
    try:
        await rig.start()
        await load.onboard(count=2)
        agents = list(load.sessions)
        for i in range(6):
            await load.send(agents[i % 2], keyed=True)
        status = rig.intake()
        rows = await _stage2_ledger_rows(load.run)
        problems = _check_stage2_ledger_integrity(load, rows)
        for item in load.sent:
            if item.accepted_pending:
                problems.append(f"flag=0 returned accepted_pending on {item.text}")
            if item.reply and any(k in item.reply for k in ("intake_delay_ms", "late", "intake_id")):
                problems.append(f"flag=0 leaked hand-off fields in reply: {list(item.reply.keys())}")
        if status["journal"]["pending"] != 0 or status["journal"]["settled_held"] != 0:
            problems.append(f"flag=0 touched BEAM journal: {status['journal']}")
        if status["forwarder"]["settled"] != {}:
            problems.append(f"flag=0 delivered through BEAM: {status['forwarder']['settled']}")
        return {
            "sent": len(load.sent),
            "checkpoints": len(rows),
            "beam_settled": status["forwarder"]["settled"],
            "problems": problems,
        }
    finally:
        await rig.stop()


async def stage2_python_killed(base: Path) -> dict:
    """Python killed while items are queued and restarted -> 0 false substrate parking, 100% recorded."""
    rig = Rig(
        base / "stage2_python_killed",
        stage2=True,
        handoff_enabled=True,
        deadline_ms=1000,
    )
    load = Load(rig, run=f"{base.name.rsplit('-', 1)[-1]}-s2pykill", direct=True)
    try:
        await rig.start()
        await load.onboard(count=2)
        agents = list(load.sessions)

        # Hold delivery via DB stall, queue 2 check-ins -> callers get accepted_pending.
        rig.db.set("stall")
        held = await asyncio.gather(
            load.send(agents[0], keyed=True),
            load.send(agents[1], keyed=True),
        )
        problems = []
        if not all(i.accepted_pending for i in held):
            problems.append("not all stalled check-ins returned accepted_pending before python kill")

        # Kill Python, restore DB, and restart Python WITHOUT waiting for substrate
        # warmup before BEAM delivers: proves startup warmup never falsely parks valid
        # non-substrate check-ins as DELIVERY_GRANT_SUBSTRATE_EXCLUDED.
        await rig.kill("python")
        rig.db.set("pass")
        rig.start_python()
        await rig.wait_for("python server", rig.python_health)
        status = await settled(rig, timeout=120.0)
        rows = await _stage2_ledger_rows(load.run)
        problems += _check_stage2_ledger_integrity(load, rows)
        if status["journal"]["parked"]:
            problems.append(f"python restart falsely parked {status['journal']['parked']} item(s)")
        return {
            "sent": len(load.sent),
            "checkpoints": len(rows),
            "parked": status["journal"]["parked"],
            "problems": problems,
        }
    finally:
        await rig.stop()


STAGE2_DRILLS = {
    fn.__name__: fn
    for fn in (
        stage2_baseline,
        stage2_db_stall,
        stage2_db_cut,
        stage2_grant_expired_park,
        stage2_paused_mid_outage,
        stage2_uds_excluded,
        stage2_drain_export_shutdown,
        stage2_python_killed,
        stage2_flag_off,
    )
}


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


async def observed(rig: Rig, unfinished: bool) -> dict:
    """The intake's state once notices have stopped changing it."""
    last, same = None, 0

    def check():
        nonlocal last, same
        state = rig.intake()
        seen = state.get("observed")
        if not seen or (seen["open"] and not unfinished):
            return None
        previous, last = last, seen["counts"]
        same = same + 1 if previous == last else 0
        # Polled every 0.25 s, so quiet for 2 s: a pause is not the end.
        return state if same >= 8 else None

    return await rig.wait_for("notices to stop", check, SETTLE_TIMEOUT_S)


async def observe_verdict(load: Load, status: dict, name: str) -> dict:
    """What the intake recorded, against what was sent and the ledger."""
    seen, counts, problems = status["observed"], status["observed"]["counts"], []
    told = await control_counts(load)
    conn = await asyncpg.connect(TEST_DB_URL)
    try:
        repeated = await conn.fetchval(
            """SELECT count(*) FROM (SELECT 1 FROM core.checkpoints WHERE report_excerpt LIKE $1
               GROUP BY report_excerpt HAVING count(*) > 1) r""", f"drill {load.run} report %",
        )
    finally:
        await conn.close()

    def expect(what: str, got, want):
        if got != want:
            problems.append(f"{what}: {got}, expected {want}")

    expect("intake state", status["state"], "observing")
    expect("reports with more than one checkpoint", repeated, 0)
    for zero in ("not_stored", "journal_error", "journal_full", "out_of_order", "arrival_repeated"):
        expect(zero, counts[zero], 0)
    accepted = seen["results"].get("accepted", 0)
    if name == "intake_down":
        # The point: the intake's absence costs no caller its answer.
        expect("callers with a receipt", told["caller_got_receipt"], told["sent"])
        if not seen["unacknowledged_before_run"]:
            problems.append("no lost notice was reported, though the intake was down")
        # One check-in per agent can lose its outcome's notice.
        if seen["open"] > AGENTS:
            problems.append(f"{seen['open']} arrivals still open")
        if accepted > told["recorded"]:
            problems.append(f"{accepted} accepted, and the ledger holds {told['recorded']}")
    elif name == "python_killed":
        # The killed server takes its unsent notices with it.
        if not 0 < counts["arrival"] <= told["sent"]:
            problems.append(f"{counts['arrival']} arrivals for {told['sent']} reports")
        # Each agent has one report under way when the server is killed.
        if counts["arrival"] - counts["outcome"] > AGENTS:
            problems.append(f"{counts['outcome']} outcomes for {counts['arrival']} arrivals")
        expect("servers heard from", seen["senders"], 2)
        if accepted > told["recorded"]:
            problems.append(f"{accepted} accepted, and the ledger holds {told['recorded']}")
    else:
        expect("arrivals", counts["arrival"], told["sent"])
        expect("outcomes", counts["outcome"], told["sent"])
        expect("missing", counts["missing"] + seen["unacknowledged"] + seen["unacknowledged_before_run"], 0)
        # A cut connection can lose the database's answer to a commit.
        unsure = seen["results"].get("unconfirmed", 0)
        if not accepted <= told["recorded"] <= accepted + unsure:
            problems.append(f"{accepted} accepted and {unsure} unconfirmed; the ledger holds {told['recorded']}")
    if name == "db_stall":
        waited = ("le_30000", "le_65000", "more")
        slow = sum(seen[kind].get(bound, 0) for kind in ("reply_ms", "reply_ms_not_accepted") for bound in waited)
        if not slow:
            problems.append("no slow reply was recorded, though the database stalled for 20 s")
    if name == "baseline":
        expect("callers with a receipt", told["caller_got_receipt"], told["sent"])
    return told | {"observed": seen, "journal_bytes": status["journal"]["bytes"], "problems": problems}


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


async def run_drill(
    name: str, gate: asyncio.Semaphore, base: Path, direct: bool = False, observe: bool = False,
) -> dict:
    async with gate:
        started = time.monotonic()
        rig = Rig(base / name, observe=observe)
        load = Load(rig, run=f"{base.name.rsplit('-', 1)[-1]}-{name}", direct=direct or observe)
        try:
            await rig.start()
            await load.onboard()
            await (OBSERVE if observe else DRILLS)[name](load)
            injected = time.monotonic()
            if observe:
                status = await observed(rig, unfinished=name in ("python_killed", "intake_down"))
                result = await observe_verdict(load, status, name)
            elif direct:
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
        result = {"drill": name + (" (direct)" if direct else " (observe)" if observe else ""), "pass": not result["problems"], "seconds": round(time.monotonic() - started, 1)} | result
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


async def run_stage2_drill(name: str, gate: asyncio.Semaphore, base: Path) -> dict:
    async with gate:
        started = time.monotonic()
        try:
            result = await STAGE2_DRILLS[name](base)
        except Exception as error:
            result = {"problems": [f"drill did not finish: {type(error).__name__}: {error}"]}
        result = {
            "drill": f"{name} (stage2)",
            "pass": not result["problems"],
            "seconds": round(time.monotonic() - started, 1),
        } | result
        print(json.dumps(result), flush=True)
        return result


async def main(
    names: list[str],
    parallel: int,
    base: Path,
    direct: bool,
    observe: bool,
    stage2: bool = False,
) -> bool:
    await require_headroom(parallel)
    await asyncio.to_thread(compile_lease_plane)
    gate = asyncio.Semaphore(parallel)
    if stage2:
        results = await asyncio.gather(*(run_stage2_drill(name, gate, base) for name in names))
    else:
        results = await asyncio.gather(
            *(run_drill(name, gate, base, direct, observe) for name in names)
        )
    return all(result["pass"] for result in results)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("drills", nargs="*", metavar="drill", help=", ".join(DRILLS))
    parser.add_argument("--parallel", type=int, default=3)
    parser.add_argument("--keep", action="store_true", help="keep the logs of a passing run")
    parser.add_argument("--direct", action="store_true", help="control: send once, straight to Python")
    parser.add_argument("--observe", action="store_true", help="stage 1: Python handles, the intake is told")
    parser.add_argument("--stage2", action="store_true", help="stage 2: Python pre-DB hand-off + delivery grant end-to-end drills")
    options = parser.parse_args()
    modes = sum([bool(options.direct), bool(options.observe), bool(options.stage2)])
    if modes > 1:
        parser.error("--direct, --observe, and --stage2 are mutually exclusive runs")
    known = STAGE2_DRILLS if options.stage2 else (OBSERVE if options.observe else DRILLS)
    if unknown := set(options.drills) - set(known):
        parser.error(f"unknown drill: {', '.join(sorted(unknown))}")
    if options.direct:
        if no_control := set(options.drills) - set(DIRECT):
            parser.error(f"no direct form, because they act on the intake: {', '.join(sorted(no_control))}")
    names = options.drills or (
        list(STAGE2_DRILLS)
        if options.stage2
        else list(OBSERVE)
        if options.observe
        else DIRECT
        if options.direct
        else default_drills()
    )
    workdir = Path(tempfile.mkdtemp(prefix="intake-drill-"))
    print(f"logs: {workdir}", flush=True)
    # Held throughout: a test run elsewhere truncates these tables.
    with test_db_lock(timeout_s=900):
        passed = asyncio.run(
            main(names, options.parallel, workdir, options.direct, options.observe, options.stage2)
        )
    if passed and not options.keep:
        shutil.rmtree(workdir)
    sys.exit(0 if passed else 1)
