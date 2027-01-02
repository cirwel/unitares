"""Start and terminal receipts, the append-only score ledger, and the call wrapper.

Section 12: write and flush an exclusive start receipt before process
creation; use atomic terminal writes and retain the first start receipt on
all paths; after an interruption, a started ID without a terminal receipt
becomes ``interrupted`` once its owned process has exited or been terminated;
a second live runner cannot acquire the ledger.
"""

from __future__ import annotations

import fcntl
import math
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from scripts.eval.cross_review_study import lanes
from scripts.eval.cross_review_study.core import (
    Clock,
    J,
    StudyError,
    bytes_entry,
    exclusive_write_json,
    incident_id,
    load_json_file,
    sha256_bytes,
    sha256_text,
    utc_text,
    write_json_file,
    atomic_write_bytes,
)
from scripts.eval.cross_review_study.replies import Validation

RECEIPT_KEYS = ("call_id", "artifact_id", "role", "family", "repeat", "scheduled", "started",
                "start_utc", "end_utc", "elapsed_ms", "exit_code", "signal", "status", "class",
                "incident", "input_sha256", "raw_inventory", "effective_model", "finish_reason",
                "usage", "recognized", "finding_count")


@dataclass
class CallSpec:
    call_id: str
    role: str  # review, judge, key, canary
    family: str
    artifact_id: str | None
    repeat: int | None
    scheduled: bool
    message: str
    validate: Callable[[bytes | None], Validation]
    sentinel: bytes | None = field(default=None, repr=False)

    def sentinel_seen(self, raw: lanes.RawResult | None, final: bytes | None) -> bool:
        streams = (raw.stdout, raw.stderr, raw.last_message, final) if raw else (final,)
        return self.sentinel is not None and any(self.sentinel in data for data in streams if data)


class CallStore:
    """Receipts for one area of P (preflight, keys or score)."""

    def __init__(self, root: Path) -> None:
        self.root = root
        root.mkdir(mode=0o700, parents=True, exist_ok=True)

    def call_dir(self, call_id: str) -> Path:
        return self.root / call_id

    def start_path(self, call_id: str) -> Path:
        return self.call_dir(call_id) / "start.json"

    def terminal_path(self, call_id: str) -> Path:
        return self.call_dir(call_id) / "terminal.json"

    def started(self, call_id: str) -> bool:
        return self.start_path(call_id).exists()

    def terminal(self, call_id: str) -> dict[str, Any] | None:
        path = self.terminal_path(call_id)
        return load_json_file(path) if path.exists() else None

    def starts(self) -> list[dict[str, Any]]:
        out = []
        if not self.root.exists():
            return out
        for child in sorted(self.root.iterdir()):
            path = child / "start.json"
            if path.exists():
                out.append(load_json_file(path))
        return out

    def terminals(self) -> list[dict[str, Any]]:
        out = []
        if not self.root.exists():
            return out
        for child in sorted(self.root.iterdir()):
            path = child / "terminal.json"
            if path.exists():
                out.append(load_json_file(path))
        return out


def empty_usage() -> dict[str, Any]:
    return {"input": None, "output": None, "cache": None, "reasoning": None, "total": None,
            "native": None}


def terminal_receipt(spec: CallSpec, *, started: bool, start_utc: str | None, end_utc: str | None,
                     elapsed_ms: int | None, exit_code: int | None, signal: int | None,
                     status: str, klass: str, incident: str | None, input_sha256: str | None,
                     raw_inventory: Mapping[str, Any], effective_model: str | None,
                     finish_reason: str | None, usage: Mapping[str, Any], recognized: str | None,
                     finding_count: int | None) -> dict[str, Any]:
    return {
        "call_id": spec.call_id, "artifact_id": spec.artifact_id, "role": spec.role,
        "family": spec.family, "repeat": spec.repeat, "scheduled": spec.scheduled,
        "started": started, "start_utc": start_utc, "end_utc": end_utc, "elapsed_ms": elapsed_ms,
        "exit_code": exit_code, "signal": signal, "status": status, "class": klass,
        "incident": incident, "input_sha256": input_sha256, "raw_inventory": dict(raw_inventory),
        "effective_model": effective_model, "finish_reason": finish_reason, "usage": dict(usage),
        "recognized": recognized, "finding_count": finding_count,
    }


def nondispatch_receipt(spec: CallSpec, status: str, klass: str, incident: str | None,
                        clock: Clock, *, end_utc: str | None = None) -> dict[str, Any]:
    now = end_utc or utc_text(clock.now())
    return terminal_receipt(spec, started=False, start_utc=None, end_utc=now, elapsed_ms=None,
                            exit_code=None, signal=None, status=status, klass=klass,
                            incident=incident, input_sha256=None, raw_inventory={},
                            effective_model=None, finish_reason=None, usage=empty_usage(),
                            recognized=None, finding_count=None)


def write_terminal(store: CallStore, receipt: Mapping[str, Any]) -> None:
    path = store.terminal_path(receipt["call_id"])
    if path.exists():
        raise StudyError("terminal receipt already exists", path=path)
    write_json_file(path, receipt)


@dataclass
class CallOutcome:
    receipt: dict[str, Any]
    value: dict[str, Any] | None
    final: bytes | None
    extracted: lanes.Extracted | None
    raw: lanes.RawResult | None


def write_start(store: CallStore, spec: CallSpec, lane: lanes.Lane, start_utc: str) -> str:
    """Flush the exclusive receipt with the timestamp that authorized the start."""
    exclusive_write_json(store.start_path(spec.call_id), {
        "call_id": spec.call_id, "role": spec.role, "family": spec.family,
        "artifact_id": spec.artifact_id, "repeat": spec.repeat, "start_utc": start_utc,
        "input_sha256": sha256_bytes(spec.message.encode("utf-8")), "executable": lane.executable,
    })
    return start_utc


RAW_FILES = ("message.txt", "stdout.bin", "stderr.bin", "final.bin", "last-message.txt", "argv.json",
             "env-names.json", "codex-probe.json", "capture.json")


def raw_inventory(call_dir: Path, *, partial: bool = False) -> dict[str, Any]:
    files = {}
    for name in RAW_FILES:
        try:
            files[name] = bytes_entry(name, (call_dir / name).read_bytes())
        except FileNotFoundError:
            continue
        except OSError:
            if not partial:
                raise
    return files


def _diagnostic_copy(value: Any) -> Any:
    """Escape isolated surrogates after classification. Raw stream bytes stay private."""
    if isinstance(value, float) and not math.isfinite(value):
        return str(value)
    if isinstance(value, str):
        return value.encode("utf-8", "backslashreplace").decode("utf-8")
    if isinstance(value, dict):
        return {_diagnostic_copy(k): _diagnostic_copy(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_diagnostic_copy(v) for v in value]
    return value


def execute(store: CallStore, spec: CallSpec, lane: lanes.Lane, *, clock: Clock,
            control: lanes.CallControl, integrity: Sequence[str] = (),
            on_start: Callable[[], None] | None = None,
            timeout_seconds: float | None = None, start_written: bool = False) -> CallOutcome:
    """Start receipt, process, extraction, validation, classification, terminal receipt.

    With ``start_written`` the caller has already written the start receipt (the
    scored runner does so under its stop-check lock).
    """
    call_dir = store.call_dir(spec.call_id)
    message_bytes = spec.message.encode("utf-8")
    input_sha = sha256_bytes(message_bytes)
    if start_written:
        start_utc = load_json_file(store.start_path(spec.call_id))["start_utc"]
    else:
        start_utc = write_start(store, spec, lane, utc_text(clock.now()))
        if on_start is not None:
            on_start()
    atomic_write_bytes(call_dir / "message.txt", message_bytes)

    def spawned(pid: int) -> None:
        write_json_file(call_dir / "process.json", lanes.spawn_record(pid, lane.executable))

    if integrity:
        raw = lanes.RawResult(started=False)
    else:
        kwargs = {} if timeout_seconds is None else {"timeout_seconds": timeout_seconds}
        raw = lanes.run_process(lane, spec.message, call_dir, spec.call_id, clock=clock,
                                control=control, on_spawn=spawned, **kwargs)
    # Trusted diagnostics and integrity evidence outrank local errors. Only
    # a successful capture supplies bytes for answer validation and final.bin.
    extracted = lanes.extract(lane, raw) if raw.started else None
    validation = final = None
    if extracted is not None and raw.runner_error is None and raw.stdin_error is None and raw.capture_error is None:
        final = extracted.final
        validation = spec.validate(final)
    if final is not None:
        atomic_write_bytes(call_dir / "final.bin", final)
    obs = lanes.observe(lane, raw, extracted, validation, integrity=integrity)
    if spec.sentinel_seen(raw, extracted.final if extracted else None) and "tool_succeeded" not in obs.integrity:
        obs.integrity.append("tool_succeeded")
    status, klass = lanes.classify(obs)
    if status == "runner_error" and raw.runner_error is None:
        raw.runner_error = raw.stdin_error
    capture = {
        "sandbox_listing": raw.sandbox_listing, "runner_error": raw.runner_error,
        "stdin_error": raw.stdin_error,
        "capture_error": raw.capture_error, "timed_out": raw.timed_out, "deadline": raw.deadline,
        "aborted": raw.aborted, "auth_abort": raw.auth_abort, "silent_auth": raw.silent_auth,
        "monotonic": raw.monotonic,
        "codex_probe": raw.codex_probe,
        "tool_attempts": None if extracted is None else extracted.tool_attempts,
        "tool_successes": None if extracted is None else extracted.tool_successes,
        "reasoning_blocks": None if extracted is None else extracted.reasoning_blocks,
        "diagnostics": [] if extracted is None else extracted.diagnostics,
        "diagnostic_evidence": [] if extracted is None else extracted.diagnostic_evidence,
        "effective_models": [] if extracted is None else extracted.effective_models,
        "validation": None if validation is None else {"status": validation.status,
                                                        "detail": validation.detail},
    }
    capture["nonstring_models"] = [] if extracted is None else extracted.nonstring_models
    capture = _diagnostic_copy(capture)
    write_json_file(call_dir / "capture.json", {**capture, "integrity": list(obs.integrity),
                                                "classification": {"status": status, "class": klass}})
    value = validation.value if validation is not None and validation.valid else None
    models = [] if extracted is None else extracted.effective_models
    effective = models[-1] if models else None
    recognized = finding_count = None
    if spec.role == "review" and value is not None:
        recognized = value["recognized"]
        finding_count = len(value["findings"])
    # Section 12: a shared closure takes a shared incident; "Otherwise use a separate
    # incident per call."
    incident = incident_id(spec.family, spec.call_id, status)
    receipt = terminal_receipt(
        spec, started=raw.started, start_utc=start_utc, end_utc=utc_text(clock.now()),
        elapsed_ms=raw.elapsed_ms, exit_code=raw.exit_code, signal=raw.signal, status=status,
        klass=klass, incident=incident, input_sha256=input_sha,
        raw_inventory=raw_inventory(call_dir, partial=raw.capture_error is not None),
        effective_model=effective,
        finish_reason=None if extracted is None else extracted.finish_reason,
        usage=empty_usage() if extracted is None else extracted.usage, recognized=recognized,
        finding_count=finding_count)
    receipt = _diagnostic_copy(receipt)
    write_terminal(store, receipt)
    return CallOutcome(receipt, value, final, extracted, raw)


def worker_error_receipt(store: CallStore, spec: CallSpec, lane: lanes.Lane, clock: Clock,
                         integrity: Sequence[str]) -> dict[str, Any]:
    """Reconcile a failed worker with its durable start and any captured evidence."""
    start = load_json_file(store.start_path(spec.call_id))
    directory = store.call_dir(spec.call_id)
    # start.json reserves an attempt. Only the post-Popen callback records process.json.
    raw = lanes.RawResult(started=(directory / "process.json").is_file(), runner_error="worker exception")
    extracted = None
    if raw.started:
        lanes.read_streams(raw, directory, lane.family)
        try:
            extracted = lanes.extract(lane, raw)
        except Exception:  # noqa: BLE001 - extraction itself may have failed in the worker
            pass
    inventory = raw_inventory(directory, partial=True)
    obs = lanes.observe(lane, raw, extracted, None, integrity=integrity)
    capture = directory / "capture.json"
    if capture.is_file():
        # Some evidence, e.g. a silent auth failure, is absent from the streams.
        saved = load_json_file(capture)
        inventory[capture.name] = bytes_entry(capture.name, capture.read_bytes())
        obs.integrity.extend(saved["integrity"])
        obs.diagnostics.extend(saved["diagnostics"])
        obs.aborted = saved["aborted"]
    status, klass = lanes.classify(obs)
    receipt = nondispatch_receipt(spec, status, klass, incident_id(spec.family, spec.call_id, status), clock)
    receipt.update(started=raw.started, start_utc=start["start_utc"], input_sha256=start["input_sha256"],
                   raw_inventory=inventory)
    if extracted is not None:
        receipt.update(usage=extracted.usage, finish_reason=extracted.finish_reason,
                       effective_model=extracted.effective_models[-1] if extracted.effective_models else None)
    return _diagnostic_copy(receipt)


def recover_interrupted(store: CallStore, specs: Mapping[str, CallSpec], clock: Clock) -> list[dict[str, Any]]:
    """Mark started IDs without a terminal receipt ``interrupted`` once their process is gone.

    Section 12: "after confirming its owned process has exited or been terminated".
    A recorded owned group that still has a member is terminated and checked again.
    When the runner stopped after preparing a sandbox but before recording the
    spawned process, the process cannot be confirmed from the receipt alone, so the
    runner refuses while that call's sandbox exists. Partial bytes are inventoried.
    """
    recovered = []
    for start in store.starts():
        call_id = start["call_id"]
        if store.terminal(call_id) is not None:
            continue
        call_dir = store.call_dir(call_id)
        if (call_dir / "spec-gap.json").exists():
            raise StudyError("unclassified receipt from a prior protocol version", path=call_dir)
        process = call_dir / "process.json"
        spawn = call_dir / "spawn.json"
        if process.exists():
            info = load_json_file(process)
            if lanes.owned_group_alive(info):
                lanes.terminate_group(int(info["pgid"]))
                if lanes.owned_group_alive(info):
                    raise StudyError(f"owned process for {call_id} is still running", path=process)
        elif spawn.exists():
            sandbox = Path(load_json_file(spawn)["sandbox"])
            if sandbox.exists():
                raise StudyError(f"cannot confirm that the process of {call_id} exited: the runner "
                                 f"stopped before recording it; confirm no process runs in "
                                 f"{sandbox}, then remove that directory", path=spawn)
        spec = specs.get(call_id)
        if spec is None:
            raise StudyError(f"started call {call_id} is not in the schedule", path=store.start_path(call_id))
        receipt = nondispatch_receipt(spec, "interrupted", "infrastructure",
                                      incident_id(spec.family, call_id, "interrupted"), clock)
        receipt["started"] = True
        receipt["start_utc"] = start["start_utc"]
        if spec.role in ("key", "canary"):
            # A safe lower bound for the next meter reading, separate from the unknown end.
            write_json_file(call_dir / "recovery.json", {"confirmed_gone_utc": receipt["end_utc"]})
        receipt["end_utc"] = None  # the actual end is unknown; recovery time is not it
        receipt["input_sha256"] = start["input_sha256"]
        receipt["raw_inventory"] = raw_inventory(call_dir)
        capture = call_dir / "capture.json"
        if capture.exists():
            # Retain durable classification evidence across a crash before terminal.json.
            receipt["raw_inventory"][capture.name] = bytes_entry(capture.name, capture.read_bytes())
        write_terminal(store, receipt)
        recovered.append(receipt)
    return recovered


# ---------------------------------------------------------------------------
# Score ledger: append-only, hash-chained, exclusively owned
# ---------------------------------------------------------------------------


class ScoreLedger:
    def __init__(self, path: Path, enrollment_sha256: str) -> None:
        self.path = path
        self.lock_path = path.with_name("ledger.lock")
        self.anchor = enrollment_sha256
        self._lock_fd: int | None = None

    def acquire(self) -> None:
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(self.lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            os.close(fd)
            raise StudyError("another runner owns the score ledger", path=self.lock_path) from exc
        self._lock_fd = fd

    def release(self) -> None:
        if self._lock_fd is not None:
            fcntl.flock(self._lock_fd, fcntl.LOCK_UN)
            os.close(self._lock_fd)
            self._lock_fd = None

    def entries(self) -> list[dict[str, Any]]:
        if not self.path.exists():
            return []
        rows = []
        for number, line in enumerate(self.path.read_text(encoding="utf-8").splitlines(), start=1):
            rows.append(_parse_ledger_line(line, number, self.path))
        return rows

    def verify(self) -> list[dict[str, Any]]:
        rows = self.entries()
        prev = self.anchor
        for index, row in enumerate(rows):
            if row["seq"] != index or row["prev"] != prev:
                raise StudyError(f"ledger chain broken at entry {index}", path=self.path)
            prev = sha256_text(J(row))
        return rows

    def append(self, event: str, call_id: str | None, payload_sha256: str | None, utc: str) -> None:
        rows = self.verify()
        prev = sha256_text(J(rows[-1])) if rows else self.anchor
        entry = {"seq": len(rows), "prev": prev, "event": event, "call_id": call_id,
                 "sha256": payload_sha256, "utc": utc}
        with open(self.path, "a", encoding="utf-8") as fh:
            fh.write(J(entry) + "\n")
            fh.flush()
            os.fsync(fh.fileno())


def _parse_ledger_line(line: str, number: int, path: Path) -> dict[str, Any]:
    import json

    try:
        row = json.loads(line)
    except ValueError as exc:
        raise StudyError(f"ledger line {number} is not JSON", path=path) from exc
    if J(row) != line:
        raise StudyError(f"ledger line {number} is not canonical", path=path)
    return row


def receipt_sha(store: CallStore, call_id: str) -> str:
    return sha256_bytes(store.terminal_path(call_id).read_bytes())
