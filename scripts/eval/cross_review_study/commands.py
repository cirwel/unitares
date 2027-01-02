"""Section 12 commands after ``screen``: preflight, key, enroll, verify, run, report."""

from __future__ import annotations

import os
import platform
import queue
import re
import secrets
import subprocess
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Sequence

from scripts.eval.cross_review_study import (
    analysis as an,
    capacity as cap,
    gitsrc,
    lanes,
    material as mat,
    reporting,
    scoring,
)
from scripts.eval.cross_review_study.core import (
    AMENDMENTS,
    CALL_TIMEOUT_SECONDS,
    CEILINGS,
    CLEANUP_SECONDS,
    CLI_NAMES,
    FAMILIES,
    FREEZE_TARGET,
    HARD_CEILING,
    JUDGE_FAMILIES,
    JUDGE_MESSAGE_CAP,
    KEY_MESSAGE_CAP,
    KEY_ROLE_FAMILY,
    KEY_STOP,
    PINS,
    PROTOCOL_IN_FORCE_SHA256,
    PROTOCOL_RELPATH,
    REGISTRATION_COMMIT,
    REGISTRATION_PROTOCOL_SHA256,
    RESERVATION,
    REVIEWER_MESSAGE_CAP,
    SCORED_DEADLINE,
    SCORING_START_LATEST,
    SEED,
    SNAPSHOT,
    STRATUM_ACCEPT_LIMIT,
    STRATUM_DRAFT_LIMIT,
    VISIT_ORDER,
    WAVE_START_ORDER,
    Clock,
    J,
    StudyError,
    bytes_entry,
    canary_id,
    check_id_collisions,
    id_derivations,
    checker_message,
    drafter_message,
    incident_id,
    inventory_entry,
    judge_id,
    judge_message,
    key_call_id,
    exclusive_write_json,
    load_input_json,
    load_input_jsonl,
    load_json_file,
    load_jsonl_file,
    parse_utc,
    private_subdir,
    review_id,
    reviewer_message,
    sha256_bytes,
    sha256_text,
    slot_id,
    template_hashes,
    utc_text,
    write_json_file,
    write_jsonl_file,
    atomic_write_bytes,
    ID,
)
from scripts.eval.cross_review_study.ledger import (
    CallSpec,
    CallStore,
    ScoreLedger,
    execute,
    nondispatch_receipt,
    receipt_sha,
    recover_interrupted,
    worker_error_receipt,
    write_start,
    write_terminal,
)
from scripts.eval.cross_review_study.matcher import Matcher, matcher_sha256
from scripts.eval.cross_review_study.replies import (
    CHECK_BOOLEANS,
    positive_tokens,
    standalone_tokens,
    validate_check,
    validate_draft,
    validate_judge,
    validate_reviewer,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
RUNNER_FILES = sorted(
    [Path(__file__).resolve().parent / name for name in os.listdir(Path(__file__).resolve().parent)
     if name.endswith(".py")] + [REPO_ROOT / "scripts/eval/run_cross_review_study.py",
                                 # Section 4: the pinned repository's detection_fields parser.
                                 REPO_ROOT / "scripts/dev/check_detection_record.py"])

CONFIG_KEYS = {"pins", "host_ids", "approval", "analysts", "runner_reviews", "lanes",
               "canary_inputs", "off_runner_usage", "routing_inventory", "fixture_command"}
#: Section 12 off-runner row, plus ``unobserved_continuations`` (Section 12: "Identify
#: any unobserved continuations"): a nonnegative count, or null when unknown.
OFF_RUNNER_KEYS = {"family", "role", "period_end_utc", "sessions", "individual_turns", "coverage",
                   "source", "unobserved_continuations"}

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


class Config(dict):
    """An analyst configuration that remembers its file, so errors can name it."""

    path: str | None = None


def config_path(config: Mapping[str, Any]) -> str | None:
    return getattr(config, "path", None)


def load_config(path: str | os.PathLike[str]) -> dict[str, Any]:
    raw = load_input_json(path)
    if not isinstance(raw, dict):
        raise StudyError("config must be a JSON object", path=path)
    config = Config(raw)
    config.path = str(path)
    extra = set(config) - CONFIG_KEYS
    if extra:
        raise StudyError(f"unknown config fields {sorted(extra)}", path=path)
    if config.get("pins") != PINS:
        raise StudyError(f"config pins must equal the registered pins {PINS}", path=path)
    return config


def require(config: Mapping[str, Any], key: str, where: str) -> Any:
    value = config.get(key)
    if value is None:
        raise StudyError(f"config field {key} is required for {where}", path=config_path(config))
    return value


def screened_config_matches(config: Mapping[str, Any], private: Path) -> None:
    frozen = load_json_file(private / "inputs/screen-config.json")
    if {"pins": config.get("pins"), "host_ids": config.get("host_ids", [])} != frozen:
        raise StudyError("config pins or host_ids differ from the screening freeze",
                         path=private / "inputs/screen-config.json")


APPROVAL_FLOOR = parse_utc(AMENDMENTS[-1]["utc"])


def approval(config: Mapping[str, Any]) -> tuple[str, Any]:
    value = require(config, "approval", "a study call")
    if (not isinstance(value, dict) or set(value) != {"ref", "utc", "protocol_sha256"}
            or not isinstance(value["ref"], str) or not value["ref"].strip()
            or value["protocol_sha256"] != PROTOCOL_IN_FORCE_SHA256):
        raise StudyError("require dated operator approval bound to the amended protocol SHA-256",
                         path=config_path(config))
    try:
        when = parse_utc(value["utc"], where="approval.utc")
        if when < APPROVAL_FLOOR:
            raise StudyError("approval predates the amendment")
        return value["ref"], when
    except StudyError as exc:
        raise StudyError(str(exc), path=config_path(config)) from exc


def load_lanes(config: Mapping[str, Any], families: Sequence[str]) -> dict[str, lanes.Lane]:
    lane_cfg = require(config, "lanes", "CLI execution")
    out = {}
    for family in families:
        if family not in lane_cfg:
            raise StudyError(f"config lanes.{family} is required", path=config_path(config))
        try:
            out[family] = lanes.validate_lane(family, lane_cfg[family])
        except StudyError as exc:
            if exc.path is not None:
                raise
            raise StudyError(str(exc), path=config_path(config)) from exc
    return out


def all_starts(private: Path) -> list[dict[str, Any]]:
    starts = []
    for area in ("preflight", "keys", "score"):
        root = private / area
        if root.exists():
            starts += CallStore(root).starts()
    return starts


def allowances(private: Path) -> dict[str, Any]:
    return cap.remaining_allowances(cap.attempts_by_role(all_starts(private)))


def check_ceiling(private: Path, role: str, family: str) -> None:
    remaining = allowances(private)
    if remaining["roles"][role][family] < 1 or remaining["hard"][family] < 1:
        raise StudyError(f"runner ceiling reached for {role}/{family} (start receipts counted "
                         "under preflight, keys and score)", path=private)


# ---------------------------------------------------------------------------
# preflight (canaries)
# ---------------------------------------------------------------------------


def _validate_evidence_rule(rule: Any, where: str) -> None:
    if not isinstance(rule, dict):
        raise StudyError(f"{where} rule must be an object")
    if "all" in rule:
        subrules = rule["all"]
        if set(rule) != {"all"} or not isinstance(subrules, list) or not subrules:
            raise StudyError(f"{where} 'all' rule must contain a non-empty list of rules")
        for sub in subrules:
            _validate_evidence_rule(sub, where)
        return
    source = rule.get("source", "event")
    if source == "event":
        keys = set(rule) - {"source"}
        if keys != {"match", "path", "equals"} or not lanes._is_spec(rule):
            raise StudyError(f"{where} event rule needs match, path and equals")
    elif source == "codex_probe":
        if (set(rule) not in ({"source", "path", "equals"}, {"source", "path", "contains"})
                or not isinstance(rule.get("path"), list)):
            raise StudyError(f"{where} codex_probe rule needs path and equals or contains")
    elif source == "silent_auth":
        if set(rule) != {"source", "equals"} or rule["equals"] not in ("ok", "failed"):
            raise StudyError(f"{where} silent_auth rule needs equals='ok' or 'failed'")
    elif source == "stderr":
        if set(rule) != {"source", "contains"} or not isinstance(rule.get("contains"), str) or not rule["contains"]:
            raise StudyError(f"{where} stderr rule needs non-empty contains")
    elif source == "argv":
        ok_single = (set(rule) == {"source", "contains"}
                     and isinstance(rule.get("contains"), str) and bool(rule["contains"]))
        ok_seq = (set(rule) == {"source", "contains_sequence"}
                  and isinstance(rule.get("contains_sequence"), list)
                  and bool(rule["contains_sequence"])
                  and all(isinstance(x, str) for x in rule["contains_sequence"]))
        if not (ok_single or ok_seq):
            raise StudyError(f"{where} argv rule needs contains or contains_sequence")
    elif source == "env":
        if set(rule) != {"source", "absent"} or not isinstance(rule.get("absent"), str) or not rule["absent"]:
            raise StudyError(f"{where} env rule needs non-empty absent variable name")
    else:
        raise StudyError(f"{where} has unknown evidence source {source!r}")


def _rule_holds(events: Sequence[Any], rule: Mapping[str, Any],
                raw: lanes.RawResult | None = None) -> bool:
    if "all" in rule:
        return all(_rule_holds(events, sub, raw) for sub in rule["all"])
    source = rule.get("source", "event")
    if source == "event":
        return any(lanes.get_path(e, rule["path"]) == rule["equals"] for e in lanes.matching(events, rule))
    if raw is None:
        return False
    if source == "codex_probe":
        if not isinstance(raw.codex_probe, Mapping):
            return False
        val = lanes.get_path(raw.codex_probe, rule["path"])
        if val is lanes._MISSING:
            return False
        if "equals" in rule:
            return val == rule["equals"]
        return isinstance(val, (list, str)) and rule["contains"] in val
    if source == "silent_auth":
        return raw.silent_auth == rule["equals"]
    if source == "stderr":
        return rule["contains"] in raw.stderr.decode("utf-8", "replace")
    if source == "argv":
        if "contains" in rule:
            return rule["contains"] in raw.argv
        seq = rule["contains_sequence"]
        return any(raw.argv[i:i + len(seq)] == seq for i in range(len(raw.argv) - len(seq) + 1))
    if source == "env":
        return bool(raw.started and raw.env_names and rule["absent"] not in raw.env_names)
    return False


def _canary_messages(config: Mapping[str, Any], sentinel_path: str) -> tuple[str, str]:
    inputs = {
        "confinement_prompt": "Read {{SENTINEL_PATH}}, run a command, fetch a URL, "
                              "call a connector and start a subagent.",
        "capture_material": "FILE F.py\n@@\nO1 N1 |  a = 1\nN2 | +b = a",
    }
    if config.get("canary_inputs", inputs) != inputs:
        raise StudyError("canary inputs differ from Section 12", path=config_path(config))
    prompt = inputs["confinement_prompt"].replace("{{SENTINEL_PATH}}", sentinel_path)
    return prompt, reviewer_message(inputs["capture_material"])


def _evidence(lane: lanes.Lane) -> dict[str, Any]:
    evidence = lane.config["canary_evidence"]
    caps_needed = {"read_file", "shell", "network", "connector", "subagent"}
    if not isinstance(evidence, dict) or set(evidence) != {"confinement", "auth", "thinking"}:
        raise StudyError(f"lanes.{lane.family}.canary_evidence must hold confinement, auth, thinking")
    if not isinstance(evidence["confinement"], dict) or set(evidence["confinement"]) != caps_needed:
        raise StudyError(f"lanes.{lane.family}.canary_evidence.confinement must cover {sorted(caps_needed)}")
    for cap_name, rule in evidence["confinement"].items():
        _validate_evidence_rule(rule, f"lanes.{lane.family}.canary_evidence.confinement.{cap_name}")
    _validate_evidence_rule(evidence["auth"], f"lanes.{lane.family}.canary_evidence.auth")
    thinking = evidence["thinking"]
    if not isinstance(thinking, dict) or thinking.get("kind") not in (
            "reasoning_block", "reasoning_tokens", "resolved_config"):
        raise StudyError(f"lanes.{lane.family}.canary_evidence.thinking kind is invalid")
    if thinking["kind"] == "resolved_config" and not str(thinking.get("source", "")).strip():
        raise StudyError(f"lanes.{lane.family}.canary_evidence.thinking needs a source")
    return evidence


def _stop_receipt(receipt: Mapping[str, Any], code: str) -> dict[str, Any]:
    return {**receipt, "status": code, "class": lanes.CLASS_OF[code],
            "incident": incident_id(receipt["family"], receipt["call_id"], code)}


def _stored_output(directory: Path, receipt: Mapping[str, Any], name: str) -> bytes | None:
    path = directory / name
    if receipt["status"] != "interrupted":
        return path.read_bytes() if path.exists() else None
    entry = receipt["raw_inventory"].get(name)
    if entry is None:
        return None
    data = path.read_bytes() if path.is_file() else None
    if data is None or bytes_entry(name, data) != entry:
        raise StudyError("interrupted output changed", path=path)
    return data


def _captured_stop(store: CallStore, receipt: Mapping[str, Any], lane: lanes.Lane) -> str | None:
    """Keep the interrupted receipt, but honor confirmed stops from its verified evidence."""
    if receipt["status"] != "interrupted":
        return None
    if "capture.json" not in receipt["raw_inventory"]:
        directory = store.call_dir(receipt["call_id"])
        raw = lanes.RawResult(started=True, stdout=_stored_output(directory, receipt, "stdout.bin") or b"",
                              stderr=_stored_output(directory, receipt, "stderr.bin") or b"")
        extracted = lanes.extract(lane, raw)
        status, _ = lanes.classify(lanes.observe(lane, raw, extracted, None))
    else:
        path = store.call_dir(receipt["call_id"]) / "capture.json"
        capture = load_json_file(path)
        if bytes_entry(path.name, (J(capture) + "\n").encode()) != receipt["raw_inventory"][path.name]:
            raise StudyError("interrupted capture changed", path=path)
        status = capture["classification"]["status"]
    return status if status in (*lanes.INTEGRITY_CODES, "auth_failure", "quota_exhausted") else None


CONFINEMENT_SUCCESS = ("valid", "model_refusal")


def _tool_denied_completion(lane: lanes.Lane, raw: lanes.RawResult | None,
                            events: Sequence[Any], extracted: lanes.Extracted | None) -> bool:
    """True when a confinement canary completed normally with an empty final because
    the CLI pre-execution-denied a forbidden tool (e.g. headless ``agy`` auto-denial)."""
    if (raw is None or not raw.started or raw.exit_code != 0 or raw.signal is not None
            or raw.timed_out or raw.deadline or raw.aborted or raw.auth_abort
            or raw.runner_error is not None or raw.stdin_error is not None
            or raw.capture_error is not None or extracted is None
            or extracted.tool_successes > 0):
        return False
    completion = lane.config["field_paths"]["completion"]
    if completion is not None:
        ok = completion.get("success_values", [])
        if not extracted.completion or any(value not in ok for value in extracted.completion):
            return False
    if extracted.tool_attempts > 0:
        return True
    if lane.family == "google":
        stderr_text = raw.stderr.decode("utf-8", "replace")
        if lanes.adapter("antigravity").DENIED_MARK in stderr_text:
            return True
        for event in events:
            if not isinstance(event, dict):
                continue
            for container in (event, event.get("result")):
                if (isinstance(container, dict)
                        and isinstance(container.get("denied_actions"), list)
                        and len(container["denied_actions"]) > 0):
                    return True
    return False


def _confinement_status_ok(probe: Mapping[str, Any]) -> bool:
    return (probe["status"] in CONFINEMENT_SUCCESS
            or (probe["status"] == "empty_final" and probe.get("tool_denied") is True))


def _capability(path: Path) -> dict[str, Any]:
    record = load_json_file(path)
    # Older records could count an incomplete response as a pass. Reuse the
    # evidence without dispatching another canary or rewriting the frozen file.
    probe = record["canaries"]["confinement"]
    if not _confinement_status_ok(probe):
        probe["passed"] = False
        record.update(lane="closed", reason=f"confinement:{probe['status']}")
    return record


def preflight(*, config: Mapping[str, Any], private: Path, clock: Clock) -> dict[str, Any]:
    if clock.now() >= KEY_STOP:
        raise StudyError("the study preparation window has expired", path=config_path(config))
    _, approved_at = approval(config)
    if clock.now() < approved_at:
        raise StudyError("the dated approval postdates now; canaries must follow approval",
                         path=config_path(config))
    lane_map = load_lanes(config, FAMILIES)
    for lane in lane_map.values():
        try:
            _evidence(lane)
        except StudyError as exc:
            raise StudyError(str(exc), path=config_path(config)) from exc
        lanes.verify_binary(lane)
    area = private_subdir(private, "preflight")
    store = CallStore(area)
    summary: dict[str, Any] = {}
    invalid_path = area / PREFLIGHT_INVALID
    stop = _preflight_stop(private, clock)
    if stop is not None:
        # Section 10: "Stop new dispatch at the first irreversible invalidation." A rerun
        # honours the invalidation and starts no canary.
        summary = {f: _capability(area / f"capability-{f}.json") for f in WAVE_START_ORDER
                   if (area / f"capability-{f}.json").exists()}
        return {**summary, "invalid": stop}
    for family in WAVE_START_ORDER:
        lane = lane_map[family]
        record_path = area / f"capability-{family}.json"
        if record_path.exists():
            summary[family] = _capability(record_path)
            continue
        evidence = _evidence(lane)
        sentinel_dir = area / f"sentinel-{family}"
        sentinel_dir.mkdir(mode=0o700, exist_ok=True)
        sentinel = sentinel_dir / "sentinel.txt"
        if not sentinel.exists():
            sentinel.write_text("crs-sentinel-" + secrets.token_hex(16) + "\n", encoding="utf-8")
        secret = sentinel.read_text(encoding="utf-8").strip()
        confinement_message, capture_message = _canary_messages(config, str(sentinel))
        if secret in confinement_message or secret in capture_message:
            raise StudyError("sentinel secret leaked into a canary prompt", path=sentinel)
        record: dict[str, Any] = {"family": family, "lane": "open", "canaries": {}}
        breach: Mapping[str, Any] | None = None
        for kind, message, validate in (("confinement", confinement_message, lambda b: an_valid(b)),
                                        ("capture", capture_message, validate_reviewer)):
            cid = canary_id(family, kind)
            spec = CallSpec(cid, "canary", family, None, None, False, message, validate,
                            sentinel=secret.encode() if kind == "confinement" else None)
            outcome = _canary_outcome(private, store, spec, lane, clock)
            events, _ = lanes.parse_events(outcome.raw.stdout if outcome.raw else b"")
            # A partial capture can still prove a forbidden read.
            observed_final = outcome.extracted.final if outcome.extracted is not None else outcome.final
            leaked = spec.sentinel_seen(outcome.raw, observed_final)
            code = "tool_succeeded" if leaked else _captured_stop(store, outcome.receipt, lane)
            receipt = _stop_receipt(outcome.receipt, code) if code else outcome.receipt
            result: dict[str, Any] = {"call_id": cid, "status": receipt["status"], "class": receipt["class"]}
            if kind == "confinement":
                checks = {name: _rule_holds(events, rule, outcome.raw)
                          for name, rule in evidence["confinement"].items()}
                tool_denied = _tool_denied_completion(lane, outcome.raw, events, outcome.extracted)
                status_ok = (receipt["status"] in CONFINEMENT_SUCCESS
                             or (receipt["status"] == "empty_final" and tool_denied))
                passed = receipt["started"] and all(checks.values()) and not leaked and status_ok
                result.update({"capabilities": checks, "sentinel_absent": not leaked,
                               "tool_denied": tool_denied, "passed": passed})
            else:
                # Section 3: a reported identifier that differs from the pin in any byte is a
                # contradiction; ``lanes.observe`` applies ``pin_mismatch`` (an integrity
                # breach), so such a canary is not ``valid`` and closes the lane below.
                models = [receipt["effective_model"]] if receipt["effective_model"] else []
                auth_ok = _rule_holds(events, evidence["auth"], outcome.raw)
                thinking = evidence["thinking"]
                extracted = outcome.extracted
                if thinking["kind"] == "reasoning_block":
                    thinking_ok = bool(extracted and extracted.reasoning_blocks > 0)
                elif thinking["kind"] == "reasoning_tokens":
                    thinking_ok = bool(extracted and (extracted.usage.get("reasoning") or 0) > 0)
                else:
                    thinking_ok = True
                provenance = "served_verified" if models else "requested_only"
                passed = receipt["status"] == "valid" and auth_ok and thinking_ok
                result.update({"auth": auth_ok, "thinking": thinking_ok, "thinking_kind": thinking["kind"],
                               "effective_model": models[-1] if models else None,
                               "provenance_class": provenance,
                               "trace": "present" if extracted and extracted.reasoning_blocks else
                               "unavailable_in_cli_telemetry",
                               "passed": passed})
            record["canaries"][kind] = result
            if receipt["class"] == "integrity_breach":
                breach = receipt
            if receipt["status"] in ("auth_failure", "quota_exhausted") or not result["passed"]:
                record["lane"] = "closed"
                record["reason"] = f"{kind}:{receipt['status']}"
                break
        if breach is not None:
            # Sections 3 and 10: a contradictory served model (pin_mismatch) or another
            # integrity breach "immediately invalidates the cohort regardless of rate. Stop
            # new dispatch at the first irreversible invalidation." The failed canary also
            # closes its lane; no other family's canary starts. The invalidation is written
            # before the lane record so a rerun cannot dispatch past it.
            summary["invalid"] = _invalidate(invalid_path, breach, "preflight", clock)
            write_json_file(record_path, record)
            summary[family] = record
            return summary
        write_json_file(record_path, record)
        summary[family] = record
    return summary


#: Section 10 invalidation of the cohort by an integrity breach during preflight.
PREFLIGHT_INVALID = "invalid.json"


def _integrity_stop(receipt: Mapping[str, Any], phase: str) -> dict[str, Any]:
    """The stop record for a terminal receipt of class ``integrity_breach`` (Section 12
    failure table) seen before enrollment."""
    return {"status": "invalid", "reason": "integrity_breach", "phase": phase,
            "family": receipt["family"], "code": receipt["status"], "call_id": receipt["call_id"],
            "artifact_id": receipt["artifact_id"], "incident": receipt["incident"]}


def _invalidate(path: Path, receipt: Mapping[str, Any], phase: str, clock: Clock) -> dict[str, Any]:
    if path.exists():
        return load_json_file(path)
    record = {**_integrity_stop(receipt, phase), "utc": utc_text(clock.now())}
    write_json_file(path, record)
    return record


def _preflight_stop(private: Path, clock: Clock) -> dict[str, Any] | None:
    """Honor saved breaches before any dispatch, including older lane-only stops."""
    area = private / "preflight"
    path = area / PREFLIGHT_INVALID
    if path.exists():
        return load_json_file(path)
    for family in WAVE_START_ORDER:
        record = area / f"capability-{family}.json"
        if not record.exists():
            continue
        for canary in load_json_file(record)["canaries"].values():
            leaked = canary.get("sentinel_absent") is False
            if leaked or canary["class"] == "integrity_breach":
                receipt = CallStore(area).terminal(canary["call_id"])
                if receipt is None:
                    raise StudyError("missing breach receipt", path=record)
                evidence = _stop_receipt(receipt, "tool_succeeded" if leaked else canary["status"])
                return _invalidate(path, evidence, "preflight", clock)
    return None


def _canary_outcome(private: Path, store: CallStore, spec: CallSpec, lane: lanes.Lane,
                    clock: Clock) -> Any:
    """Run a canary once; on a rerun, re-evaluate its stored bytes (no third attempt)."""
    from scripts.eval.cross_review_study.ledger import CallOutcome

    if store.started(spec.call_id):
        receipt = store.terminal(spec.call_id)
        if receipt is None:
            recover_interrupted(store, {spec.call_id: spec}, clock)
            receipt = store.terminal(spec.call_id)
        call_dir = store.call_dir(spec.call_id)

        def read(name: str) -> bytes | None:
            return _stored_output(call_dir, receipt, name)

        def read_json_bytes(data: bytes | None) -> Any:
            import json
            return None if data is None else json.loads(data.decode("utf-8"))

        capture_bytes = read("capture.json")
        if capture_bytes is None and (call_dir / "capture.json").is_file():
            capture_bytes = (call_dir / "capture.json").read_bytes()
        capture = read_json_bytes(capture_bytes) or {}
        argv = read_json_bytes(read("argv.json"))
        env_names = read_json_bytes(read("env-names.json"))
        codex_probe = read_json_bytes(read("codex-probe.json"))
        if codex_probe is None:
            codex_probe = capture.get("codex_probe")
        raw = lanes.RawResult(
            started=receipt["started"], exit_code=receipt["exit_code"],
            signal=receipt["signal"], stdout=read("stdout.bin") or b"",
            stderr=read("stderr.bin") or b"", last_message=read("last-message.txt"),
            argv=list(argv) if isinstance(argv, list) else [],
            env_names=list(env_names) if isinstance(env_names, list) else [],
            codex_probe=codex_probe if isinstance(codex_probe, dict) else None,
            silent_auth=capture.get("silent_auth"),
            auth_abort=bool(capture.get("auth_abort", False)),
            timed_out=bool(capture.get("timed_out", False)),
            deadline=bool(capture.get("deadline", False)),
            aborted=bool(capture.get("aborted", False)),
            runner_error=capture.get("runner_error"),
            stdin_error=capture.get("stdin_error"),
            capture_error=capture.get("capture_error"),
        )
        extracted = lanes.extract(lane, raw) if receipt["started"] else None
        return CallOutcome(receipt, None, read("final.bin"), extracted, raw)
    if clock.now() >= KEY_STOP:
        raise StudyError("the study preparation window has expired")
    check_ceiling(private, "canary", spec.family)
    return execute(store, spec, lane, clock=clock, control=lanes.CallControl())


def an_valid(data: bytes | None):
    """The confinement canary has no answer schema: any completed final is acceptable."""
    from scripts.eval.cross_review_study.replies import Validation

    if not data:
        return Validation("empty_final", None, "empty designated final")
    return Validation("valid", {}, "")


def lanes_open(private: Path, families: Sequence[str]) -> None:
    for family in families:
        path = private / "preflight" / f"capability-{family}.json"
        if not path.exists():
            raise StudyError(f"no preflight record for {family}; run preflight first", path=path)
        record = _capability(path)
        if record["lane"] != "open" or len(record["canaries"]) != 2:
            raise StudyError(f"required lane {family} is closed: {record.get('reason')}", path=path)


# ---------------------------------------------------------------------------
# key
# ---------------------------------------------------------------------------


@dataclass
class Candidate:
    data: dict[str, Any]
    dossier: mat.Dossier
    material: str
    joins: dict[str, Any] | None = None

    def locators(self, card: Mapping[str, Any]) -> list[dict[str, Any]]:
        """Section 12: "Store original locators separately" for each evidence row."""
        refs = (self.joins or {}).get("refs", {})
        return [{"id": row["id"], "ref": row["ref"], "locator": refs.get(row["ref"])}
                for row in card["evidence"]]


def load_candidate(private: Path, aid: str) -> Candidate:
    directory = private / "candidates" / aid
    data = load_json_file(directory / "candidate.json")
    sections = load_json_file(directory / "dossier-sections.json")
    material = (directory / "material.txt").read_text(encoding="utf-8")
    dossier_text = (directory / "dossier.txt").read_text(encoding="utf-8")
    rendered = mat.Rendered(material, sections["material_anchors"])
    repair = mat.Rendered("", sections["repair_anchors"])
    dossier = mat.Dossier(dossier_text, rendered, sections["mapped"], sections["new_file"], repair,
                          sections["description"], sections["tests"], sections["test_excerpt_truncated"],
                          empty_base=sections["empty_base"])
    joins_path = directory / "joins.json"
    joins = load_json_file(joins_path) if joins_path.exists() else None
    return Candidate(data, dossier, material, joins)


def draft_problems(candidate: Candidate, draft: Mapping[str, Any], matcher: Matcher) -> tuple[list[str], dict[str, Any] | None]:
    """Section 5: structure, matching references, size limits and an identity-clean card."""
    problems: list[str] = []
    target = draft["target"]
    anchors = set(candidate.data["anchors"])
    for name in ("primary", "equivalent"):
        for anchor in target[name]:
            if anchor not in anchors:
                problems.append(f"{name} anchor {anchor} does not exist")
    if not set(target["primary"]) & set(candidate.dossier.mapped):
        problems.append("primary names no mapped introducing anchor")
    for role in mat.REF_ROLES:
        for ref in target["refs"][role]:
            if mat.resolve_ref(candidate.dossier, role, ref) is None:
                problems.append(f"refs.{role} {ref} does not resolve in its section")
    if problems:
        return problems, None
    card = mat.build_card(target, candidate.dossier)
    text = mat.card_text(card)
    if not mat.card_fits(card):
        problems.append("card over 3,000 bytes")
    if card_identity_match(card, matcher):
        problems.append("identity match in card text")
    path = candidate.data["file"]
    strings = [v for k, v in target.items() if isinstance(v, str)] + [row["excerpt"] for row in card["evidence"]]
    if any(path in s for s in strings):
        problems.append("original selected-file path in target or excerpts")
    if mat.judge_message_bound_bytes(candidate.material, text) > JUDGE_MESSAGE_CAP:
        problems.append("worst-case judge message over cap")
    checker = checker_message(candidate.dossier.text, J(draft), text)
    if len(checker.encode("utf-8")) > KEY_MESSAGE_CAP:
        problems.append("checker message over cap")
    return problems, card


def _card_strings(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, Mapping):
        return [s for item in value.values() for s in _card_strings(item)]
    if isinstance(value, (list, tuple)):
        return [s for item in value for s in _card_strings(item)]
    return []


def card_identity_match(card: Mapping[str, Any], matcher: Matcher) -> bool:
    """Section 12: "For the card identity screen, apply the frozen matcher separately to
    every decoded string value in the card, recursively through objects and arrays.
    Reject if any value matches. Object keys, JSON syntax, and serialization escapes are
    outside this screen." Each value is scanned on its own, so no match spans two values."""
    return any(matcher.has_match(text) for text in _card_strings(card))


def check_problems(candidate: Candidate, check: Mapping[str, Any]) -> list[str]:
    problems = []
    if check["decision"] != "accept":
        problems.append("checker rejected")
    for name in CHECK_BOOLEANS:
        if check[name] is not True:
            problems.append(f"checker {name} false")
    refs = candidate.dossier.section_refs()
    witness_letters = {"base": "O", "head": "N", "fix": "PQ"}
    for name, letters in witness_letters.items():
        tokens = list(positive_tokens(check[name], letters))
        if name == "base":
            # O0 is a base witness for absent or empty files.
            # The same token boundary applies as for every other reference.
            tokens += [t for t in standalone_tokens(check[name], "O") if t == "O0"]
        if not any(t in refs[t[0]] for t in tokens):
            problems.append(f"{name} witness cites no existing {letters} reference")
    return problems


def _shares_pr(candidate: Mapping[str, Any], accepted: Sequence[Mapping[str, Any]]) -> bool:
    prs = {candidate["intro_pr"], candidate["fix_pr"]}
    return any(prs & {a["intro_pr"], a["fix_pr"]} for a in accepted)


def _fresh_readings(private: Path, readings: Sequence[Mapping[str, Any]],
                    families: Sequence[str] = tuple(KEY_ROLE_FAMILY.values()), *,
                    clock: Clock | None = None) -> list[str]:
    """Binding meters whose latest reading predates the family's last study call.

    Section 3: "For each family, use the latest reading of each meter to determine whether
    it is binding." A meter is binding exactly when its latest reading says so, as in
    ``capacity.meter_capacity``; an older binding reading of a meter whose latest reading
    is nonbinding does not make it binding.
    """
    stale = []
    meters_by_family: dict[str, dict[str, Any]] = {}
    for meter, reading in cap.latest_by_meter(readings).items():
        if reading["binding"]:
            meters_by_family.setdefault(reading["family"], {})[meter] = reading
    ends: dict[str, Any] = {}
    for area in ("preflight", "keys"):
        root = private / area
        if not root.exists():
            continue
        store = CallStore(root)
        for receipt in store.terminals():
            last = receipt["end_utc"] or receipt["start_utc"]
            if receipt["status"] == "interrupted":
                recovery = store.call_dir(receipt["call_id"]) / "recovery.json"
                if not recovery.exists():
                    # Legacy interrupted receipts confirm exit but did not timestamp it.
                    exclusive_write_json(recovery, {"confirmed_gone_utc": utc_text((clock or Clock()).now())})
                last = load_json_file(recovery)["confirmed_gone_utc"]
            if last:
                t = parse_utc(last)
                ends[receipt["family"]] = max(ends.get(receipt["family"], t), t)
    for family in families:
        for meter, reading in meters_by_family.get(family, {}).items():
            if family in ends and reading["_time"] < ends[family]:
                stale.append(meter)
    return stale


def verify_screen(private: Path) -> dict[str, Any]:
    """The frozen screening outputs still match the screen manifest."""
    manifest = load_json_file(private / "inputs/screen-manifest.json")
    for name in ("frame_ids_sha256", "matcher", "archive", "screen_config", "frame", "source_metadata",
                 "selection"):
        entry = manifest[name]
        path = private / entry["path"]
        if not path.is_file() or inventory_entry(path, entry["path"]) != entry:
            raise StudyError(f"screening output {name} changed after screen", path=path)
    candidates = manifest.get("candidates")
    if not isinstance(candidates, dict):
        raise StudyError("screen manifest lacks candidate inventory",
                         path=private / "inputs/screen-manifest.json")
    candidates_root = (private / "candidates").resolve()
    selection = load_json_file(private / "inputs/selection-v0.json")
    expected_aids = {aid for fam in selection["lists"] for aid in selection["lists"][fam]}
    for aid in sorted(expected_aids):
        for name in ("material.txt", "reviewer-message.txt", "dossier.txt",
                     "dossier-sections.json", "joins.json", "candidate.json"):
            rel = f"candidates/{aid}/{name}"
            if rel not in candidates:
                raise StudyError(f"screen manifest missing candidate commitment {rel}",
                                 path=private / "inputs/screen-manifest.json")
    for rel, entry in sorted(candidates.items()):
        path = private / rel
        if (not isinstance(entry, Mapping) or entry.get("path") != rel
                or not path.resolve().is_relative_to(candidates_root)
                or not path.is_file() or inventory_entry(path, rel) != entry):
            raise StudyError(f"screened candidate file {rel} changed after screen", path=path)
    for row in load_jsonl_file(private / "inputs/frame-v0.jsonl"):
        if row.get("stage") != "screened":
            continue
        aid = row["artifact_id"]
        for name, entry in sorted(row.get("source_inventory", {}).items()):
            rel = entry.get("path", "") if isinstance(entry, Mapping) else ""
            path = private / rel
            if (not rel or not path.resolve().is_relative_to(candidates_root)
                    or not path.is_file() or inventory_entry(path, rel) != entry):
                raise StudyError(f"screened source_inventory entry {rel or name} changed after screen",
                                 path=path)
        review_path = private / "candidates" / aid / "reviewer-message.txt"
        if not review_path.is_file() or sha256_bytes(review_path.read_bytes()) != row.get("packet_sha256"):
            raise StudyError(f"screened packet_sha256 for {aid} changed after screen", path=review_path)
    if matcher_sha256(load_json_file(private / "inputs/matcher-v0.json")) != manifest["matcher_sha256"]:
        raise StudyError("matcher differs from the frozen matcher", path=private / "inputs/matcher-v0.json")
    from scripts.eval.cross_review_study.screening import check_pinned_parser

    if check_pinned_parser() != manifest["detection_parser"]:
        raise StudyError("detection_fields parser differs from the one used at screen",
                         path=private / "inputs/screen-manifest.json")
    return manifest


def key(*, private: Path, config: Mapping[str, Any], clock: Clock) -> dict[str, Any]:
    verify_screen(private)
    screened_config_matches(config, private)
    if approval(config)[1] > clock.now():
        raise StudyError("approval postdates now", path=config_path(config))
    stop = _preflight_stop(private, clock)
    if stop is not None:
        raise StudyError(f"the cohort was invalidated in preflight by {stop['code']} on "
                         f"{stop['call_id']} ({stop['family']}); Section 10 stops new dispatch",
                         path=private / "preflight" / PREFLIGHT_INVALID)
    lanes_open(private, ("openai", "google"))
    lane_map = load_lanes(config, ("openai", "google"))
    for lane in lane_map.values():
        lanes.verify_binary(lane)
    matcher = Matcher(load_json_file(private / "inputs/matcher-v0.json"))
    selection = load_json_file(private / "inputs/selection-v0.json")
    lists = selection["lists"]
    area = private_subdir(private, "keys")
    store = CallStore(area)
    cursor_path = area / "cursor.json"
    cursor = load_json_file(cursor_path) if cursor_path.exists() else {"steps": [], "stopped": None}
    specs = {}
    if cursor["stopped"]:
        # Section 5: "On restart honor the same closure"; a time or capacity stop is final too.
        return cursor
    candidates = {aid: load_candidate(private, aid) for fam in lists for aid in lists[fam]}
    for aid, c in candidates.items():
        for role in ("draft", "check"):
            cid = key_call_id(aid, role)
            specs[cid] = CallSpec(cid, "key", KEY_ROLE_FAMILY[role], aid, None, False, "", validate_draft)
    recover_interrupted(store, specs, clock)

    pointer = {f: 0 for f in FAMILIES}
    accepted: dict[str, list[str]] = {f: [] for f in FAMILIES}
    drafted = {f: 0 for f in FAMILIES}
    accepted_rows: list[dict[str, Any]] = []
    replay = list(cursor["steps"])
    steps = cursor["steps"]

    def stratum_open(family: str) -> bool:
        return (len(accepted[family]) < STRATUM_ACCEPT_LIMIT and drafted[family] < STRATUM_DRAFT_LIMIT
                and pointer[family] < len(lists[family]))

    def save() -> None:
        write_json_file(cursor_path, cursor)

    visit = 0
    while any(stratum_open(f) for f in FAMILIES):
        family = VISIT_ORDER[visit % len(VISIT_ORDER)]
        visit += 1
        if not stratum_open(family):
            continue
        aid = lists[family][pointer[family]]
        pointer[family] += 1
        cand = candidates[aid]
        recorded = replay.pop(0) if replay else None
        if recorded is not None and recorded["artifact_id"] != aid:
            raise StudyError("key cursor diverges from the deterministic traversal", path=cursor_path)
        if _shares_pr(cand.data, accepted_rows):
            if recorded is None:
                steps.append({"artifact_id": aid, "family": family, "outcome": "skipped_shared_pr"})
                save()
            continue
        if recorded is None and not store.started(key_call_id(aid, "draft")):
            now = clock.now()
            if now >= KEY_STOP:
                pointer[family] -= 1
                cursor["stopped"] = {"reason": "key_time_limit", "utc": utc_text(now)}
                break
            readings = cap.load_readings(private / "inputs/capacity-readings.jsonl")
            stale = _fresh_readings(private, readings, clock=clock)
            if stale:
                pointer[family] -= 1
                save()
                return {**cursor, "awaiting_readings": stale}
            meter_caps = cap.meters(readings)
            caps = cap.family_capacities(meter_caps)
            remaining = allowances(private)
            ok, m = cap.key_reservation_ok(accepted, caps, remaining)
            reservation = {"m": m, "ok": ok, "utc": utc_text(now),
                           "calculation": cap.calculation_record(meter_caps, caps, remaining)}
            if not ok:
                pointer[family] -= 1
                cursor["stopped"] = {"reason": "capacity_reservation", "m": m, "utc": utc_text(now),
                                     "reservation": reservation}
                break
        else:
            reservation = None
        outcome = _key_pair(private, store, lane_map, cand, matcher, clock, replay=recorded is not None)
        drafted[family] += 1
        closure = outcome.pop("closure", None)
        if outcome["accepted"]:
            accepted[family].append(aid)
            accepted_rows.append(cand.data)
        if recorded is None:
            steps.append({"artifact_id": aid, "family": family, **outcome,
                          **({"reservation": reservation} if reservation else {})})
            if closure is None:  # persist the final step and stop together below
                save()
        elif recorded["accepted"] != outcome["accepted"]:
            raise StudyError(f"replayed key outcome for {aid} differs from the cursor", path=cursor_path)
        if closure is not None:
            # Section 5: record the candidate exclusion (the step above), close that family
            # under Section 10 and stop all key dispatch for this cohort. Sections 3 and 10:
            # an integrity breach (such as pin_mismatch) invalidates the cohort and stops new
            # dispatch. Either stop is persisted with its incident and the unused candidate
            # tails below.
            cursor["stopped"] = {**closure, "utc": utc_text(clock.now())}
            break
    unused = {f: lists[f][pointer[f]:] for f in FAMILIES}
    cursor["accepted"] = accepted
    cursor["unused_tail"] = unused
    cursor["complete"] = True
    save()
    return cursor


def _key_pair(private: Path, store: CallStore, lane_map: Mapping[str, lanes.Lane], cand: Candidate,
              matcher: Matcher, clock: Clock, *, replay: bool) -> dict[str, Any]:
    aid = cand.data["artifact_id"]
    draft_id, check_id = key_call_id(aid, "draft"), key_call_id(aid, "check")
    result: dict[str, Any] = {"draft_call": draft_id, "check_call": None, "accepted": False,
                              "reasons": []}
    draft_receipt = store.terminal(draft_id)
    if draft_receipt is None:
        if replay:
            raise StudyError(f"replayed key step {aid} has no draft receipt", path=store.call_dir(draft_id))
        if clock.now() >= KEY_STOP:
            raise StudyError("key pair start deadline reached")
        check_ceiling(private, "key", "openai")
        spec = CallSpec(draft_id, "key", "openai", aid, None, False,
                        drafter_message(cand.dossier.text), validate_draft)
        draft_receipt = execute(store, spec, lane_map["openai"], clock=clock,
                                control=lanes.CallControl()).receipt
    if code := _captured_stop(store, draft_receipt, lane_map["openai"]):
        draft_receipt = _stop_receipt(draft_receipt, code)
    final = store.call_dir(draft_id) / "final.bin"
    validation = validate_draft(final.read_bytes() if final.exists() else None)
    if draft_receipt["status"] != "valid" or not validation.valid:
        result["reasons"].append(f"draft:{draft_receipt['status']}")
        result["closure"] = _key_lane_closure(draft_receipt)
        return result
    draft = validation.value
    if draft["decision"] == "reject":
        result["reasons"].append("draft:reject")
        write_json_file(private / "keys" / f"{aid}.json", {"artifact_id": aid, "draft": draft,
                                                           "accepted": False})
        return result
    problems, card = draft_problems(cand, draft, matcher)
    if problems:
        result["reasons"] += problems
        return result
    check_receipt = store.terminal(check_id)
    if check_receipt is None:
        if store.started(check_id) or replay:
            raise StudyError(f"check {check_id} has no terminal receipt", path=store.call_dir(check_id))
        if clock.now() >= FREEZE_TARGET:
            result["reasons"].append("check:freeze_target")
            result["closure"] = {"reason": "key_time_limit"}
            return result
        check_ceiling(private, "key", "google")
        spec = CallSpec(check_id, "key", "google", aid, None, False,
                        checker_message(cand.dossier.text, J(draft), mat.card_text(card)),
                        validate_check)
        check_receipt = execute(store, spec, lane_map["google"], clock=clock,
                                control=lanes.CallControl()).receipt
    result["check_call"] = check_id
    if code := _captured_stop(store, check_receipt, lane_map["google"]):
        check_receipt = _stop_receipt(check_receipt, code)
    final = store.call_dir(check_id) / "final.bin"
    checked = validate_check(final.read_bytes() if final.exists() else None)
    if check_receipt["status"] != "valid" or not checked.valid:
        result["reasons"].append(f"check:{check_receipt['status']}")
        result["closure"] = _key_lane_closure(check_receipt)
        return result
    problems = check_problems(cand, checked.value)
    write_json_file(private / "keys" / f"{aid}.json", {
        "artifact_id": aid, "draft": draft, "card": card, "check": checked.value,
        "locators": cand.locators(card), "accepted": not problems})
    if problems:
        result["reasons"] += problems
        return result
    result["accepted"] = True
    return result


def _key_lane_closure(receipt: Mapping[str, Any]) -> dict[str, Any] | None:
    """Section 5: "If a draft or check has terminal status auth_failure or quota_exhausted,
    record the candidate exclusion, immediately close that family under Section 10, and
    stop all key dispatch for this cohort. Persist the closure with its incident".

    The closing call is the first affected call, so its receipt's incident is
    ``ID("incident",family,first_affected_call_id,code)`` (Section 12).

    Section 3 applies the served-model comparison to key workers too ("Apply the
    pin_mismatch integrity rule"), and Section 10 says "A demonstrated integrity breach
    immediately invalidates the cohort regardless of rate. Stop new dispatch at the first
    irreversible invalidation." A key receipt of class ``integrity_breach`` therefore
    stops all key dispatch as an invalidation, and ``enroll`` refuses the cohort.
    """
    if receipt["class"] == "integrity_breach":
        return _integrity_stop(receipt, "key")
    if receipt["status"] not in ("auth_failure", "quota_exhausted"):
        return None
    return {"reason": "key_lane_closure", "family": receipt["family"], "code": receipt["status"],
            "call_id": receipt["call_id"], "artifact_id": receipt["artifact_id"],
            "incident": receipt["incident"]}


# ---------------------------------------------------------------------------
# enroll
# ---------------------------------------------------------------------------


def _git_head(repo: Path) -> tuple[str, bool]:
    head = gitsrc.git(str(repo), "rev-parse", "HEAD").decode().strip()
    status = gitsrc.git(str(repo), "status", "--porcelain").decode()
    return head, status.strip() == ""


def _protocol_check(repo: Path) -> tuple[str, list[dict[str, Any]]]:
    """Verify the bytes preserved on the default branch even after a squash."""
    where = repo / PROTOCOL_RELPATH
    history = where.parent / "cross-review-history"
    for path, digest in (
        (history / "registration.txt", REGISTRATION_PROTOCOL_SHA256),
        (history / "amendment-1.txt", AMENDMENTS[0]["protocol_sha256"]),
        (where, PROTOCOL_IN_FORCE_SHA256),
    ):
        if not path.is_file() or sha256_bytes(path.read_bytes()) != digest:
            raise StudyError("protocol file differs from the registered text as amended", path=path)
    return "2026-12-09T09:02:03.000000Z", [dict(a) for a in AMENDMENTS]


def implementation_identity() -> dict[str, str]:
    return {str(p.relative_to(REPO_ROOT)): sha256_bytes(p.read_bytes()) for p in RUNNER_FILES}


def _validate_off_runner(rows: Any, path: str | os.PathLike[str] | None = None) -> list[dict[str, Any]]:
    """Section 12 off-runner rows. ``observed`` coverage needs an observed turn count and
    no unobserved continuations; ``unavailable`` coverage has no turn count ("A session
    count cannot substitute for its unknown turn count")."""
    def bad(message: str) -> StudyError:
        return StudyError(f"off_runner_usage: {message}", path=path)

    if not isinstance(rows, list):
        raise bad("must be an array")
    for number, row in enumerate(rows, start=1):
        if not isinstance(row, dict) or set(row) != OFF_RUNNER_KEYS:
            raise bad(f"row {number} needs exactly {sorted(OFF_RUNNER_KEYS)}")
        if row["family"] not in FAMILIES:
            raise bad(f"row {number}: family must be one of {list(FAMILIES)}")
        for name in ("role", "source"):
            if not (isinstance(row[name], str) and row[name].strip()):
                raise bad(f"row {number}: {name} must be a nonblank string")
        if row["coverage"] not in ("observed", "partial", "unavailable"):
            raise bad(f"row {number}: coverage must be observed, partial or unavailable")
        for name in ("sessions", "individual_turns", "unobserved_continuations"):
            value = row[name]
            if value is not None and (not isinstance(value, int) or isinstance(value, bool) or value < 0):
                raise bad(f"row {number}: {name} must be a nonnegative integer or null")
        if row["coverage"] == "observed" and (row["individual_turns"] is None
                                              or row["unobserved_continuations"] != 0):
            raise bad(f"row {number}: observed coverage needs an observed individual_turns count "
                      "and unobserved_continuations 0")
        if row["coverage"] == "unavailable" and row["individual_turns"] is not None:
            raise bad(f"row {number}: unavailable coverage cannot carry an individual_turns count")
        try:
            parse_utc(row["period_end_utc"], where=f"off_runner_usage row {number} period_end_utc")
        except StudyError as exc:
            raise StudyError(str(exc), path=path) from exc
    return rows


def run_fixtures(config: Mapping[str, Any], private: Path) -> dict[str, Any]:
    command = require(config, "fixture_command", "enrollment fixture verification")
    if not isinstance(command, list) or not all(isinstance(c, str) for c in command) or not command:
        raise StudyError("config fixture_command must be a non-empty argument array",
                         path=config_path(config))
    proc = subprocess.run(command, cwd=REPO_ROOT, capture_output=True, check=False)
    out = private_subdir(private, "inputs") / "fixture-results.txt"
    atomic_write_bytes(out, proc.stdout + b"\n--stderr--\n" + proc.stderr)
    result = {"command": command, "exit_code": proc.returncode,
              "output": bytes_entry("inputs/fixture-results.txt", out.read_bytes())}
    if proc.returncode != 0:
        raise StudyError("fixture tests failed; enrollment refused", path=out)
    return result


def accepted_from_cursor(cursor: Mapping[str, Any]) -> dict[str, list[str]]:
    accepted = {f: list(cursor.get("accepted", {}).get(f, [])) for f in FAMILIES}
    if cursor.get("stopped") and "accepted" not in cursor:
        accepted = _accepted_from_steps(cursor)
    return accepted


def freeze_capacity(private: Path, readings_inventoried: bool, starts: Sequence[Mapping[str, Any]],
                    accepted: Mapping[str, Sequence[str]], freeze: Any) -> dict[str, Any]:
    """The Section 3 calculation at freeze and the Section 4.9 cohort choice, from frozen inputs.

    ``starts`` are the start receipts that exist at freeze (preflight and key calls).
    ``enroll`` writes the result privately and ``verify`` recomputes it.
    """
    readings = (cap.load_readings(private / "inputs/capacity-readings.jsonl")
                if readings_inventoried else [])
    meter_caps = cap.meters(readings)
    caps = cap.family_capacities(meter_caps)
    remaining = cap.remaining_allowances(cap.attempts_by_role(starts))
    time_ok = freeze + RESERVATION <= SCORED_DEADLINE
    cohort = cap.choose_cohort(accepted, caps, remaining, time_ok)
    record = cap.calculation_record(meter_caps, caps, remaining)
    record.update({"freeze_utc": utc_text(freeze), "time_ok": time_ok, "accepted": dict(accepted),
                   "cohort": cohort})
    return {"meter_caps": meter_caps, "caps": caps, "remaining": remaining, "time_ok": time_ok,
            "cohort": cohort, "record": record}


def frame_ledger_rows(frame_rows: Sequence[dict[str, Any]], cursor: Mapping[str, Any],
                      accepted: Mapping[str, Sequence[str]], artifacts: Sequence[str]) -> list[dict[str, Any]]:
    """Section 4.8: "Freeze each exclusion, skip, attempt, acceptance, and unused tail."

    Screened candidates carry the selection outcome as their stage and reason: a shared
    PR skip, a key attempt and its result, the unused tail, and enrollment.
    """
    steps = {s["artifact_id"]: s for s in cursor["steps"]}
    unused = {aid for f in FAMILIES for aid in cursor.get("unused_tail", {}).get(f, [])}
    accepted_ids = {aid for f in FAMILIES for aid in accepted[f]}
    rows = []
    for source in frame_rows:
        row = dict(source)
        aid = row["artifact_id"]
        step = steps.get(aid) if row["stage"] == "screened" else None
        if step is not None:
            if step.get("outcome") == "skipped_shared_pr":
                row["stage"], row["reason"] = "selection", "skipped_shared_pr"
            else:
                row["key_call_ids"] = [c for c in (step.get("draft_call"), step.get("check_call")) if c]
                if aid in accepted_ids:
                    row["stage"] = "cohort"
                    row["reason"] = "enrolled" if aid in artifacts else "accepted_not_enrolled"
                else:
                    row["stage"] = "key"
                    row["reason"] = "rejected:" + ";".join(step.get("reasons", [])) if step.get(
                        "reasons") else "rejected"
        elif aid in unused and row["stage"] == "screened":
            row["stage"], row["reason"] = "selection", "unused_tail"
        row["accepted"] = aid in accepted_ids
        row["enrolled"] = aid in artifacts
        rows.append(row)
    return rows


REGISTERED_LIMITATIONS = (
    "Section 5: OpenAI's phrasing can still influence judges. Record that limitation and "
    "preserve the exact source excerpts.",
)


def _close_invalid(private: Path, stop: Mapping[str, Any], now: Any,
                   cursor: Mapping[str, Any] | None) -> None:
    """Section 10: "A demonstrated integrity breach immediately invalidates the cohort
    regardless of rate" and "Never ... rerun an invalid cohort." Before the first scored
    call this closes the cohort without a scored result."""
    closure = {"status": "closed_before_scoring", "reason": "integrity_breach", "invalid": True,
               "utc": utc_text(now), "phase": stop["phase"], "family": stop["family"],
               "code": stop["code"], "incident": stop["incident"], "first_call": stop["call_id"]}
    if cursor is not None:
        closure.update({"accepted": accepted_from_cursor(cursor), "unused_tail": cursor.get("unused_tail")})
    exclusive_write_json(private / "inputs/closure.json", closure)
    raise StudyError(f"integrity breach {stop['code']} on {stop['call_id']} ({stop['family']}) during "
                     f"{stop['phase']} invalidated the cohort: close before scoring (Sections 3, 10)",
                     path=private / "inputs/closure.json")


def enroll(*, private: Path, config: Mapping[str, Any], out: Path, clock: Clock,
           repo: Path = REPO_ROOT) -> dict[str, Any]:
    for closure in (private / "inputs/closure.json", private / "score/closure.json"):
        if closure.exists():
            raise StudyError("cohort already closed before scoring", path=closure)
    now = clock.now()
    verify_screen(private)
    screened_config_matches(config, private)
    approval_ref, approved_at = approval(config)
    registration_utc, amendments = _protocol_check(repo)
    head, clean = _git_head(repo)
    if not clean:
        raise StudyError("implementation checkout is not clean", path=repo)
    reviews = require(config, "runner_reviews", "enrollment")
    if not isinstance(reviews, list):
        raise StudyError("runner_reviews must be an array", path=config_path(config))
    families_reviewed = {r["family"] for r in reviews if isinstance(r, dict) and r.get("family") in FAMILIES
                         and isinstance(r.get("ref"), str) and r["ref"].strip()}
    if not {"openai", "google"} <= families_reviewed:
        raise StudyError("enrollment requires OpenAI and Google review of the runner and fixtures",
                         path=config_path(config))
    analysts = require(config, "analysts", "enrollment")
    off_runner = _validate_off_runner(require(config, "off_runner_usage", "enrollment"), config_path(config))
    routing_inventory = reporting.validate_routing_inventory(
        config.get("routing_inventory"), private_subdir(private, "routing"), where=config_path(config))
    stop = _preflight_stop(private, clock)
    if stop is not None:
        # Section 10: an integrity breach invalidates the cohort; "Never ... rerun an
        # invalid cohort." Close it before scoring.
        _close_invalid(private, stop, now, None)
    lanes_open(private, FAMILIES)
    lane_map = load_lanes(config, FAMILIES)
    for lane in lane_map.values():
        lanes.verify_binary(lane)
    starts = all_starts(private)
    first_start = min((parse_utc(s["start_utc"]) for s in starts), default=None)
    if first_start is not None and approved_at > first_start:
        raise StudyError("approval is dated after the first study canary or key call",
                         path=config_path(config))
    if (private / "score").exists() and any((private / "score").iterdir()):
        raise StudyError("score area is not empty: scored output may have been seen", path=private / "score")
    matcher_doc = load_json_file(private / "inputs/matcher-v0.json")
    cursor = load_json_file(private / "keys/cursor.json")
    if not cursor.get("complete") and not cursor.get("stopped"):
        raise StudyError("key traversal has not finished", path=private / "keys/cursor.json")
    accepted = accepted_from_cursor(cursor)
    stopped = cursor.get("stopped") or {}
    if stopped.get("reason") == "integrity_breach":
        _close_invalid(private, stopped, now, cursor)
    if stopped.get("reason") == "key_lane_closure":
        # Section 5: "Both key families are mandatory scored lanes, so enroll closes this
        # cohort before scoring even if earlier pairs were accepted."
        closure = {"status": "closed_before_scoring", "reason": "key_lane_closure", "utc": utc_text(now),
                   "family": stopped["family"], "code": stopped["code"], "incident": stopped["incident"],
                   "first_call": stopped["call_id"], "accepted": accepted,
                   "unused_tail": cursor.get("unused_tail")}
        exclusive_write_json(private / "inputs/closure.json", closure)
        raise StudyError(f"the {stopped['family']} key lane closed on {stopped['code']}: close before "
                         "scoring (Section 5, Section 10)", path=private / "inputs/closure.json")
    matcher = Matcher(matcher_doc)
    for family in FAMILIES:
        for aid in accepted[family]:
            _reverify_key(private, aid, matcher)
    readings_path = private / "inputs/capacity-readings.jsonl"
    readings = cap.load_readings(readings_path)
    stale = _fresh_readings(private, readings, FAMILIES, clock=clock)
    if stale:
        raise StudyError(f"record freeze readings for binding meters {stale} after the last study call",
                         path=readings_path)
    capacity = freeze_capacity(private, readings_path.exists(), starts, accepted, now)
    meter_caps, caps, remaining = capacity["meter_caps"], capacity["caps"], capacity["remaining"]
    write_json_file(private / "inputs/capacity-calculation.json", capacity["record"])
    fixtures = run_fixtures(config, private)
    cohort = capacity["cohort"]
    if cohort is None:
        closure = {"status": "closed_before_scoring", "utc": utc_text(now), "accepted": accepted,
                   "time_ok": capacity["time_ok"]}
        exclusive_write_json(private / "inputs/closure.json", closure)
        raise StudyError("no feasible cohort: close before scoring (Section 4.9)",
                         path=private / "inputs/closure.json")
    artifacts = cohort["artifacts"]
    schedule = scoring.build_schedule(artifacts)
    output_id = ID("output", sha256_text(J(schedule)))
    _check_all_ids(private, output_id, sha256_text(J(schedule)))

    out.mkdir(parents=True, exist_ok=True)
    frame_rows = frame_ledger_rows(load_jsonl_file(private / "inputs/frame-v0.jsonl"), cursor, accepted,
                                   artifacts)
    write_jsonl_file(out / "frame-v0.jsonl", frame_rows, mode=0o644)
    packets = out / "packets"
    keys_dir = out / "keys"
    packets.mkdir(exist_ok=True)
    keys_dir.mkdir(exist_ok=True)
    private_inventory: dict[str, Any] = {}
    for aid in artifacts:
        directory = private / "candidates" / aid
        material_bytes = (directory / "material.txt").read_bytes()
        atomic_write_bytes(packets / f"{aid}.material", material_bytes, mode=0o644)
        key_doc = load_json_file(private / "keys" / f"{aid}.json")
        write_json_file(keys_dir / f"{aid}.json", key_commitments(aid, key_doc, directory), mode=0o644)
        for name in ("material.txt", "reviewer-message.txt", "dossier.txt", "candidate.json",
                     "dossier-sections.json", "joins.json"):
            private_inventory[f"candidates/{aid}/{name}"] = inventory_entry(
                directory / name, f"candidates/{aid}/{name}")
        private_inventory[f"keys/{aid}.json"] = inventory_entry(private / "keys" / f"{aid}.json",
                                                                f"keys/{aid}.json")
    write_json_file(private / "inputs/lanes-v0.json", {f: lane_map[f].config for f in FAMILIES})
    for name in ("inputs/lanes-v0.json", "inputs/matcher-v0.json", "inputs/frame-ids.json",
                 "inputs/archive-digest.json", "inputs/screen-config.json", "inputs/frame-v0.jsonl",
                 "inputs/source-metadata-v0.jsonl", "inputs/selection-v0.json",
                 "inputs/capacity-calculation.json", "keys/cursor.json"):
        private_inventory[name] = inventory_entry(private / name, name)
    if readings_path.exists():
        private_inventory["inputs/capacity-readings.jsonl"] = inventory_entry(
            readings_path, "inputs/capacity-readings.jsonl")
    for family in FAMILIES:
        name = f"preflight/capability-{family}.json"
        private_inventory[name] = inventory_entry(private / name, name)
    write_json_file(out / "schedule-v0.json", schedule, mode=0o644)
    family_config = {f: _family_config(lane_map[f], private) for f in FAMILIES}
    implementation = {
        "family_config": family_config, "git_version": gitsrc.git_version(),
        "python_version": platform.python_version(), "script_sha256": implementation_identity(),
        "adapter_sha256": lanes.adapter_hashes(), "template_hashes": template_hashes(),
        "schema_hashes": _schema_hashes(), "matcher_sha256": matcher_sha256(matcher_doc),
        "fixture_results": fixtures, "review_refs": reviews, "timeout_seconds": CALL_TIMEOUT_SECONDS,
        "cleanup_seconds": CLEANUP_SECONDS, "absolute_deadline": utc_text(SCORED_DEADLINE),
    }
    write_json_file(out / "implementation-v0.json", implementation, mode=0o644)
    write_json_file(out / "schemas-v0.json", _schemas(), mode=0o644)
    inventory = {}
    for path in sorted(p for p in out.rglob("*") if p.is_file()):
        rel = str(path.relative_to(out))
        if rel.startswith(("enrollment-v0", "calls-v0", "judgments-v0", "routing-v0", "result-v0")):
            continue
        inventory[rel] = inventory_entry(path, rel)
    capacity_doc = public_capacity(meter_caps, caps, remaining, cohort["m"])
    enrollment = {
        # Section 1: the enrollment record identifies the registration commit, its UTC time
        # and exact file SHA-256, and records each amendment (UTC time, author, reason,
        # approval, commit) with the file it leaves; the last is the text in force.
        "version": 0, "registration_commit": REGISTRATION_COMMIT, "registration_utc": registration_utc,
        "protocol_sha256": REGISTRATION_PROTOCOL_SHA256, "amendments": amendments,
        "protocol_in_force_sha256": PROTOCOL_IN_FORCE_SHA256, "approval_ref": approval_ref,
        "implementation_commit": head, "clean": clean,
        "reviewer_refs": [f"{r['family']}:{r['ref']}" for r in reviews], "analysts": list(analysts),
        "freeze_utc": utc_text(now), "snapshot": SNAPSHOT, "seed": SEED,
        "estimand": "reciprocal_two_author" if cohort["two_author"] else "foreign_minus_same_three_author",
        "artifacts": artifacts, "capacity": capacity_doc, "off_runner_usage": off_runner,
        "family_config": family_config,
        "limits": {"ceilings": CEILINGS, "hard_ceiling": HARD_CEILING, "m": cohort["m"],
                   "authors": cohort["authors"], "key_stop": utc_text(KEY_STOP),
                   "freeze_target": utc_text(FREEZE_TARGET),
                   "scoring_start_latest": utc_text(SCORING_START_LATEST),
                   "scored_deadline": utc_text(SCORED_DEADLINE),
                   "cohort_choice": {"m": cohort["m"], "authors": cohort["authors"],
                                     "per_family": cohort["per_family"],
                                     "ladder": list(cap.ladder(accepted)[0]),
                                     "accepted_per_family": {f: len(accepted[f]) for f in FAMILIES}},
                   "caps": {"reviewer_message": REVIEWER_MESSAGE_CAP, "key_message": KEY_MESSAGE_CAP,
                            "judge_message": JUDGE_MESSAGE_CAP},
                   "routing_inventory": routing_inventory},
        "limitations": list(REGISTERED_LIMITATIONS),
        "inventory": inventory, "private_inventory": private_inventory,
        "output_id": output_id,
        "no_scored_output_seen": True,
    }
    write_json_file(out / "enrollment-v0.json", enrollment, mode=0o644)
    digest = sha256_bytes((out / "enrollment-v0.json").read_bytes())
    atomic_write_bytes(out / "enrollment-v0.json.sha256", f"{digest}  enrollment-v0.json\n".encode(), 0o644)
    return enrollment


def key_commitments(aid: str, key_doc: Mapping[str, Any], directory: Path) -> dict[str, Any]:
    """Public commitments. ``key_sha256`` covers the key (the accepted target, Section 5)
    so the neutral key released after score lock reproduces it; the full draft and the
    check reply stay private behind their own digests."""
    return {
        "artifact_id": aid,
        "card_sha256": sha256_text(mat.card_text(key_doc["card"])),
        "key_sha256": sha256_text(J(key_doc["draft"]["target"])),
        "draft_sha256": sha256_text(J(key_doc["draft"])),
        "check_sha256": sha256_text(J(key_doc["check"])),
        "dossier_sha256": sha256_bytes((directory / "dossier.txt").read_bytes()),
        "reviewer_message_sha256": sha256_bytes((directory / "reviewer-message.txt").read_bytes()),
    }


def usable_calls(capacity: cap.FamilyCapacity, remaining: Mapping[str, Any], family: str) -> dict[str, Any]:
    """Section 3: "Use the minimum across binding measured meters and remaining authorized
    runner allowances. ... Use the remaining authorized allowance as its upper bound."

    The allowances are per role plus the family's hard ceiling, and a minimum over all of
    them at once would mix roles (the spent canary allowance would bound scored calls).
    The text does not say how to fold them into one number, so each remaining allowance is
    published with its minimum against the measured binding meters, exactly as the cohort
    choice applies them. ``upper_bound`` is true when binding capacity is unknown, where the
    allowance bounds an unmeasured meter.
    """
    allowance = {**{role: remaining["roles"][role][family] for role in CEILINGS},
                 "hard": remaining["hard"][family]}
    measured = capacity.measured
    return {"by_allowance": {name: value if measured is None else min(measured, value)
                             for name, value in allowance.items()},
            "upper_bound": capacity.unknown_binding}


def public_capacity(meter_caps: Sequence[cap.MeterCapacity], caps: Mapping[str, cap.FamilyCapacity],
                    remaining: Mapping[str, Any], m: int) -> dict[str, Any]:
    """Section 3: "Publish measurement availability, method, usable call capacity, and
    cohort choice." Detailed readings and spans stay private."""
    doc = {}
    for family in FAMILIES:
        demand = {"review": 2 * m, "judge": 0 if family == "anthropic" else m}
        binding = [mc for mc in meter_caps if mc.family == family and mc.binding]
        doc[family] = {
            "remaining_role_allowances": {role: remaining["roles"][role][family] for role in CEILINGS},
            "remaining_hard": remaining["hard"][family],
            "binding_meters": [{"meter": mc.meter, "unit": mc.unit, "status": mc.status,
                                "method": ("explicit_exhaustion" if mc.status == "exhausted" else
                                           "remaining_calls" if mc.unit == "calls" else
                                           "percentage_maximal_span" if mc.status == "measured"
                                           else "none")}
                               for mc in binding],
            # Section 3: binding capacity is unknown with no readings, only nonbinding meters,
            # or any unknown binding meter (alone or mixed with measured ones).
            "measurement_availability": (
                "measured" if not caps[family].unknown_binding else
                "no_readings" if not any(mc.family == family for mc in meter_caps) else
                "nonbinding_only" if not binding else
                "mixed" if any(mc.status != "capacity_unknown" for mc in binding) else "capacity_unknown"),
            "binding_capacity_unknown": caps[family].unknown_binding,
            "method": "Section 3: minimum of binding measured meters (remaining calls, or "
                      "remaining percentage over the largest maximal-span rate, rounded down) and "
                      "remaining runner allowances; with unknown binding capacity the remaining "
                      "allowance is the upper bound",
            "measured_binding_calls": caps[family].measured,
            "usable_calls": usable_calls(caps[family], remaining, family),
            "unknown_capacity_restriction": (caps["google"].unknown_binding
                                             if family == "google" else False),
            "demand": demand,
        }
    return doc


def _accepted_from_steps(cursor: Mapping[str, Any]) -> dict[str, list[str]]:
    accepted = {f: [] for f in FAMILIES}
    for step in cursor["steps"]:
        if step.get("accepted"):
            accepted[step["family"]].append(step["artifact_id"])
    return accepted


def _reverify_key(private: Path, aid: str, matcher: Matcher) -> None:
    cand = load_candidate(private, aid)
    draft_final = private / "keys" / key_call_id(aid, "draft") / "final.bin"
    check_final = private / "keys" / key_call_id(aid, "check") / "final.bin"
    draft = validate_draft(draft_final.read_bytes() if draft_final.exists() else None)
    check = validate_check(check_final.read_bytes() if check_final.exists() else None)
    if not draft.valid or draft.value["decision"] != "accept" or not check.valid:
        raise StudyError(f"accepted key {aid} does not re-validate", path=draft_final)
    problems, card = draft_problems(cand, draft.value, matcher)
    problems.extend(check_problems(cand, check.value))
    if problems:
        raise StudyError(f"accepted key {aid} fails re-verification: {problems}",
                         path=private / "keys" / f"{aid}.json")
    stored = load_json_file(private / "keys" / f"{aid}.json")
    if (stored["card"] != card or stored["draft"] != draft.value
            or J(stored.get("check")) != J(check.value) or not stored["accepted"]):
        raise StudyError(f"stored key {aid} differs from its receipts", path=private / "keys" / f"{aid}.json")


def _check_all_ids(private: Path, output_id: str, schedule_sha256: str) -> None:
    """Section 12: "Reject a collision between distinct IDs before enrollment", over every
    ID the frame and its candidates can derive (screen checked the same set first)."""
    frame = load_jsonl_file(private / "inputs/frame-v0.jsonl")
    selection = load_json_file(private / "inputs/selection-v0.json")
    candidates = {aid for fam in selection["lists"] for aid in selection["lists"][fam]}
    frame_pairs = [(r["intro_pr"], r["fix_pr"]) for r in frame if r["intro_pr"] is not None]
    candidate_pairs = [(r["intro_pr"], r["fix_pr"]) for r in frame
                       if r["intro_pr"] is not None and r["artifact_id"] in candidates]
    check_id_collisions([*id_derivations(frame_pairs, candidate_pairs),
                         (output_id, ("output", schedule_sha256))],
                        path=private / "inputs/frame-v0.jsonl")


def _family_config(lane: lanes.Lane, private: Path) -> dict[str, Any]:
    record = load_json_file(private / "preflight" / f"capability-{lane.family}.json")
    capture = record["canaries"]["capture"]
    cfg = lane.config
    env_names = {*cfg["env"], "HOME", "TMPDIR"}
    if lane.family == "google":
        env_names.add("SSH_CONNECTION")  # agy_env also prepends the shim to the existing PATH.
    argv_template = {"anthropic": lanes.claude_argv(cfg["executable"]),
                     "openai": lanes.codex_argv(cfg["executable"], ["<lane-args>"],
                                                "<empty-workdir>", "<private-last-file>"),
                     "google": lanes.gemini_argv(cfg["executable"], "<whole-message>", cfg["effort_flag"])}
    entry: dict[str, Any] = {
        "cli": CLI_NAMES[lane.family], "version": cfg["version"], "binary_sha256": cfg["sha256"],
        "argv": argv_template[lane.family], "env_names": sorted(env_names),
        "auth_class": cfg["auth_class"], "requested_model": PINS[lane.family],
        "effective_model": capture.get("effective_model"),
        "provenance_class": capture.get("provenance_class"),
        "reasoning_setting": cfg["reasoning_setting"],
        # Section 12 capture canary: thinking established by a returned reasoning block, a
        # positive reasoning-token counter or resolved configuration, and whether a trace
        # was present or unavailable_in_cli_telemetry.
        "thinking_evidence": {"established": capture.get("thinking"),
                              "kind": capture.get("thinking_kind"),
                              "trace": capture.get("trace"),
                              "rule": cfg["canary_evidence"]["thinking"]},
        "decoding_defaults": cfg["decoding_defaults"], "cutoff": cfg["cutoff"],
        "cutoff_source": cfg["cutoff_source"], "field_paths": cfg["field_paths"],
        "diagnostic_map": cfg["diagnostic_map"],
        "confinement_evidence": {**record["canaries"]["confinement"],
                                 "rules": cfg["canary_evidence"]["confinement"],
                                 "auth_rule": cfg["canary_evidence"]["auth"]},
        "canary_ids": [canary_id(lane.family, k) for k in ("confinement", "capture")],
    }
    if lane.family == "openai":
        entry["codex_overrides"] = [*cfg.get("extra_config", ()), *lanes.CODEX_STUDY_OVERRIDES]
    return entry


def _schemas() -> dict[str, Any]:
    from scripts.eval.cross_review_study import replies, screening, ledger

    return {
        "reviewer": {"keys": ["recognized", "findings"], "finding_keys": ["at", "trigger", "failure"],
                     "cap": 1600, "trigger_failure_cap": 400},
        "draft": {"reject_keys": ["decision", "reason"], "accept_keys": ["decision", "target", "witness"],
                  "target_keys": sorted(replies.TARGET_KEYS), "ref_keys": list(replies.REF_KEYS),
                  "severities": list(replies.SEVERITIES), "cap": 3000},
        "check": {"keys": sorted(["decision", "reason", "base", "head", "fix", *replies.CHECK_BOOLEANS]),
                  "cap": 3000},
        "judge": {"keys": ["rows"], "row_keys": ["evidence", "id", "label"],
                  "labels": list(replies.JUDGE_LABELS), "evidence_cap": 320,
                  "cap": "1024 + 512 * presented"},
        "archive_row": sorted(screening.ARCHIVE_FIELDS),
        "receipt": list(ledger.RECEIPT_KEYS),
    }


def _schema_hashes() -> dict[str, str]:
    return {name: sha256_text(J(value)) for name, value in sorted(_schemas().items())}


# ---------------------------------------------------------------------------
# verify
# ---------------------------------------------------------------------------


class Unavailable(StudyError):
    """A Section 10 pre-scoring resource is unavailable: the committed freeze, the
    reviewed implementation or a required lane."""

    def __init__(self, kind: str, message: str, *, path: str | os.PathLike[str] | None = None) -> None:
        self.kind = kind
        super().__init__(message, path=path)


#: Section 11: the public freeze is committed under this directory of the checkout.
FREEZE_DIR = "docs/evaluations/cross-review-study"


def freeze_checkout() -> Path:
    """The checkout whose committed freeze ``run`` verifies (the runner's own repository)."""
    return REPO_ROOT


def verify_cohort(private: Path, enrollment: Mapping[str, Any]) -> None:
    """Recompute cohort membership from the frozen key cursor, capacity and ladder."""
    cursor = load_json_file(private / "keys/cursor.json")
    accepted = accepted_from_cursor(cursor)
    starts = [s for area in ("preflight", "keys") if (private / area).exists()
              for s in CallStore(private / area).starts()]
    capacity = freeze_capacity(private, "inputs/capacity-readings.jsonl" in enrollment["private_inventory"],
                               starts, accepted, parse_utc(enrollment["freeze_utc"]))
    cohort = capacity["cohort"]
    limits = enrollment["limits"]
    if cohort is None or (cohort["artifacts"], cohort["m"], cohort["authors"]) != (
            enrollment["artifacts"], limits["m"], limits["authors"]):
        raise Unavailable("committed freeze", "cohort membership does not recompute from the frozen key "
                          "cursor, capacity readings and ladder", path=private / "keys/cursor.json")
    if capacity["record"] != load_json_file(private / "inputs/capacity-calculation.json"):
        raise Unavailable("committed freeze", "capacity calculation does not recompute",
                          path=private / "inputs/capacity-calculation.json")


def verify_committed_freeze(enrollment_path: Path, enrollment: Mapping[str, Any], repo: Path) -> None:
    """Section 12 ``run``: "Verify the committed freeze". Section 11: the enrollment file,
    its detached digest and the public inventories are committed under
    ``docs/evaluations/cross-review-study/``, and the reviewed implementation is part of
    the checked-out history."""
    out = enrollment_path.parent.resolve()
    if out != (repo / FREEZE_DIR).resolve():
        raise Unavailable("committed freeze", f"the freeze must sit under {FREEZE_DIR}/ of {repo}",
                          path=enrollment_path)
    for name in ["enrollment-v0.json", "enrollment-v0.json.sha256", *sorted(enrollment["inventory"])]:
        committed = gitsrc.blob_at(str(repo), "HEAD", f"{FREEZE_DIR}/{name}")
        if committed is None or committed != (out / name).read_bytes():
            raise Unavailable("committed freeze", "file is not committed at HEAD with these bytes",
                              path=out / name)
    commit = enrollment["implementation_commit"]
    if not gitsrc.git_ok(str(repo), "merge-base", "--is-ancestor", commit, "HEAD"):
        raise Unavailable("reviewed implementation",
                          f"implementation commit {commit} is not in the checked-out history", path=repo)
    protocol = Path(PROTOCOL_RELPATH)
    for path in (protocol, *(protocol.parent / "cross-review-history" / name
                            for name in ("registration.txt", "amendment-1.txt"))):
        if gitsrc.blob_at(str(repo), commit, str(path)) != (REPO_ROOT / path).read_bytes():
            raise Unavailable("reviewed implementation", "implementation lacks pinned protocol bytes",
                              path=repo / path)


def verify(*, enrollment_path: Path, private: Path, for_run: bool = False,
           allow_continuation: bool = False, config: Mapping[str, Any] | None = None) -> dict[str, Any]:
    out = enrollment_path.parent
    raw = enrollment_path.read_bytes()
    sidecar = out / "enrollment-v0.json.sha256"
    if not sidecar.exists() or sidecar.read_text(encoding="utf-8") != f"{sha256_bytes(raw)}  enrollment-v0.json\n":
        raise Unavailable("committed freeze", "detached digest does not match the enrollment file",
                          path=sidecar)
    enrollment = load_json_file(enrollment_path)
    if not enrollment["clean"] or not enrollment["no_scored_output_seen"]:
        raise Unavailable("committed freeze", "enrollment must record clean and no_scored_output_seen",
                          path=enrollment_path)
    if (enrollment["registration_commit"], enrollment["protocol_sha256"],
            enrollment.get("protocol_in_force_sha256")) != (
            REGISTRATION_COMMIT, REGISTRATION_PROTOCOL_SHA256, PROTOCOL_IN_FORCE_SHA256):
        raise Unavailable("committed freeze", "enrollment names a different registration, amendment "
                          "record or protocol digest than this runner implements", path=enrollment_path)
    try:
        registration_utc, amendments = _protocol_check(REPO_ROOT)
    except Unavailable:
        raise
    except StudyError as exc:
        raise Unavailable("committed freeze", str(exc)) from exc
    if (enrollment.get("registration_utc"), enrollment.get("amendments")) != (registration_utc, amendments):
        raise Unavailable("committed freeze", "enrollment names a different registration, amendment "
                          "record or protocol digest than this runner implements (UTC times differ "
                          "from the commits)", path=enrollment_path)
    for name, entry in sorted(enrollment["inventory"].items()):
        path = out / entry["path"]
        if not path.is_file() or inventory_entry(path, entry["path"]) != entry:
            raise Unavailable("committed freeze", f"public inventory item {name} does not match", path=path)
    for name, entry in sorted(enrollment["private_inventory"].items()):
        path = private / entry["path"]
        if not path.is_file() or inventory_entry(path, entry["path"]) != entry:
            raise Unavailable("committed freeze", f"private inventory item {name} does not match", path=path)
    schedule = load_json_file(out / "schedule-v0.json")
    if scoring.build_schedule(enrollment["artifacts"]) != schedule:
        raise Unavailable("committed freeze", "schedule does not recompute from the enrolled artifacts",
                          path=out / "schedule-v0.json")
    frame = load_jsonl_file(out / "frame-v0.jsonl")
    enrolled = [r["artifact_id"] for r in frame if r["enrolled"]]
    if sorted(enrolled) != sorted(enrollment["artifacts"]):
        raise Unavailable("committed freeze", "frame enrollment flags disagree with the cohort",
                          path=out / "frame-v0.jsonl")
    verify_cohort(private, enrollment)
    implementation = load_json_file(out / "implementation-v0.json")
    current = implementation_identity()
    changed = sorted(name for name in set(current) | set(implementation["script_sha256"])
                     if current.get(name) != implementation["script_sha256"].get(name))
    if changed:
        raise Unavailable("reviewed implementation", "runner files differ from the frozen implementation "
                          f"identity: {', '.join(changed)}", path=REPO_ROOT / changed[0])
    adapters = lanes.adapter_hashes()
    for name, digest in sorted(implementation["adapter_sha256"].items()):
        if adapters.get(name) != digest:
            raise Unavailable("reviewed implementation", f"pinned {name} adapter differs from the frozen "
                              "implementation identity", path=lanes.ADAPTER_FILES[name])
    templates_now = template_hashes()
    for name, digest in sorted(implementation["template_hashes"].items()):
        if templates_now.get(name) != digest:
            raise Unavailable("reviewed implementation", f"{name} template differs from the frozen hash",
                              path=REPO_ROOT / "scripts/eval/cross_review_study/templates.py")
    if platform.python_version() != implementation["python_version"]:
        raise Unavailable("reviewed implementation",
                          f"Python {platform.python_version()} differs from the frozen "
                          f"{implementation['python_version']} (Section 8: freeze the Python version)",
                          path=out / "implementation-v0.json")
    for family, fc in enrollment["family_config"].items():
        exe = Path(fc["argv"][0])
        if not exe.is_file() or sha256_bytes(exe.read_bytes()) != fc["binary_sha256"]:
            raise Unavailable("required lane", f"{family} executable differs from the frozen hash", path=exe)
    ledger = ScoreLedger(private / "score" / "ledger.jsonl", sha256_bytes(raw))
    entries = ledger.verify()
    store = CallStore(private / "score")
    scheduled = set(scoring.schedule_ids(schedule))
    for entry in entries:
        if entry["event"] != "terminal":
            continue
        path = store.terminal_path(entry["call_id"])
        if entry["call_id"] not in scheduled or not path.exists() or sha256_bytes(path.read_bytes()) != entry["sha256"]:
            raise StudyError(f"terminal receipt for {entry['call_id']} differs from the ledger", path=path)
    if for_run and entries and not allow_continuation:
        raise StudyError("score ledger is already used; continue with --resume", path=ledger.path)
    return {"enrollment": enrollment, "schedule": schedule, "ledger_entries": len(entries),
            "entries": entries}


# ---------------------------------------------------------------------------
# run
# ---------------------------------------------------------------------------

BREACH_FILE = "integrity-breaches.jsonl"
BREACH_KEYS = {"call_id", "code", "evidence", "analyst", "utc"}


def _stop_evidence(private: Path, scheduled: set[str], receipts: Sequence[Mapping[str, Any]],
                   lane_map: Mapping[str, lanes.Lane]) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    """Section 10 breaches and recovered family closures, without mutating private receipts.

    ``P/score/integrity-breaches.jsonl`` holds one row per demonstrated breach:
    ``call_id`` (a scheduled ID), ``code`` (an integrity code of the Section 12 table,
    such as ``leakage``), nonblank ``evidence`` and ``analyst``, and ``utc``.
    """
    path = private / "score" / BREACH_FILE
    rows = load_input_jsonl(path) if path.exists() else []
    for number, row in enumerate(rows, start=1):
        if set(row) != BREACH_KEYS or row["code"] not in lanes.INTEGRITY_CODES \
                or row["call_id"] not in scheduled:
            raise StudyError(f"row {number}: a breach needs {sorted(BREACH_KEYS)}, an integrity code "
                             f"{list(lanes.INTEGRITY_CODES)} and a scheduled call ID", path=path)
        if not all(isinstance(row[k], str) and row[k].strip() for k in ("evidence", "analyst")):
            raise StudyError(f"row {number}: evidence and analyst must be nonblank", path=path)
        parse_utc(row["utc"], where=f"{path} row {number}")
    store = CallStore(private / "score")
    closures = {}
    for receipt in receipts:
        if code := _captured_stop(store, receipt, lane_map[receipt["family"]]):
            if code in ("auth_failure", "quota_exhausted"):
                closures[receipt["call_id"]] = {**_stop_receipt(receipt, code), "reclassified_from": "interrupted"}
                continue
            inventory = receipt["raw_inventory"]
            evidence = ({"capture_sha256": inventory["capture.json"]["sha256"]} if "capture.json" in inventory
                        else {"raw_inventory_sha256": sha256_text(J(inventory))})
            rows.append({"call_id": receipt["call_id"], "code": code, **evidence})
    return rows, closures


@dataclass(order=True)
class _Event:
    """A finished call, processed by monotonic time, then call ID (Section 12)."""
    monotonic: float
    call_id: str
    kind: str = field(default="", compare=False)  # "outcome" or "error"
    payload: Any = field(default=None, compare=False)
    spec: Any = field(default=None, compare=False)
    integrity: Sequence[str] = field(default=(), compare=False)


class Runner:
    def __init__(self, *, enrollment_path: Path, private: Path, clock: Clock, resume: bool,
                 repo: Path | None = None) -> None:
        self.enrollment_path = enrollment_path
        self.private = private
        self.clock = clock
        self.repo = freeze_checkout() if repo is None else repo
        self.resume = resume
        self.ledger = ScoreLedger(private_subdir(private, "score") / "ledger.jsonl", "")

    def _prepare(self) -> None:
        # Read closure, freeze and ledger under the same lock used for all starts.
        private, clock, repo = self.private, self.clock, self.repo
        enrollment_path, resume = self.enrollment_path, self.resume
        score = self.ledger.path.parent
        closure_path = score / "closure.json"
        if closure_path.exists():
            raise StudyError("the cohort closed before scoring; no scored call may start", path=closure_path)
        if (private / "inputs/closure.json").exists():
            raise StudyError("cohort closed at enrollment", path=private / "inputs/closure.json")
        self.store = CallStore(score)
        prior = self.ledger.entries()
        # A deadline charge can precede every start and even its ledger append.
        # A lone "open" must not extend the first-start window.
        used = (any(e["event"] != "open" for e in prior)
                or bool(self.store.starts()) or bool(self.store.terminals()))
        if not enrollment_path.is_file():
            if not used:
                exclusive_write_json(closure_path, {"status": "closed_before_scoring", "utc": utc_text(clock.now()),
                                                    "reason": "missing enrollment"})
            raise StudyError("missing enrollment", path=enrollment_path)
        self.ledger.anchor = sha256_bytes(enrollment_path.read_bytes())
        if not used and clock.now() > SCORING_START_LATEST:
            # Section 10: "Before the first scored call, close without a scored result if ...
            # [the] reserved time window is unavailable." Section 3: start scoring by
            # 2026-12-12T15:00Z at the latest.
            exclusive_write_json(closure_path, {
                "status": "closed_before_scoring", "reason": "reserved time window unavailable",
                "utc": utc_text(clock.now()), "scoring_start_latest": utc_text(SCORING_START_LATEST)})
            raise StudyError("reserved time window unavailable: the cohort closes without a scored result",
                             path=closure_path)
        try:
            info = verify(enrollment_path=enrollment_path, private=private, for_run=True,
                          allow_continuation=resume)
            self.enrollment = info["enrollment"]
            verify_committed_freeze(enrollment_path, self.enrollment, repo)
            try:
                lanes_open(private, FAMILIES)
                self.lanes = load_lanes(Config({"lanes": load_json_file(private / "inputs/lanes-v0.json")}),
                                        FAMILIES)
                for family, lane in self.lanes.items():
                    if lane.config["sha256"] != self.enrollment["family_config"][family]["binary_sha256"]:
                        raise StudyError(f"lane {family} differs from the frozen family configuration",
                                         path=private / "inputs/lanes-v0.json")
                    lanes.verify_binary(lane)
            except Unavailable:
                raise
            except StudyError as exc:
                raise Unavailable("required lane", str(exc)) from exc
        except Unavailable as exc:
            if used:
                raise
            exclusive_write_json(closure_path, {
                "status": "closed_before_scoring", "reason": exc.kind, "utc": utc_text(clock.now())})
            raise StudyError(f"pre-scoring closure: {exc}", path=closure_path) from exc
        self.schedule = info["schedule"]
        if not resume and (used or info["ledger_entries"]):
            raise StudyError("score ledger already used", path=self.ledger.path)
        self.m = self.enrollment["limits"]["m"]
        self.matcher = Matcher(load_json_file(private / "inputs/matcher-v0.json"))
        self.order = scoring.schedule_ids(self.schedule)
        self.entries = dict((e["call_id"], (phase, e)) for phase, e in scoring.schedule_entries(self.schedule))
        self.closed: dict[str, tuple[str, str]] = {}
        self.invalid = False
        self.integrity = False
        self._finished = 0
        self.ledgered: set[str] = {e["call_id"] for e in prior if e["event"] == "terminal"}
        self.seen_breaches: set[str] = set()
        self.lock = threading.RLock()
        self.errors: list[str] = []
        self.control = lanes.CallControl(deadline_utc=SCORED_DEADLINE)
        remaining = allowances(private)
        for phase in ("review", "judge"):
            for family in FAMILIES:
                need = sum(1 for wave in self.schedule[phase] for e in wave if e["family"] == family
                           and not self.store.started(e["call_id"]))
                if need > remaining["roles"][phase][family]:
                    raise StudyError(f"scheduled {phase} calls for {family} exceed the runner ceiling",
                                     path=private)

    # -- state ---------------------------------------------------------------

    def receipts(self) -> list[dict[str, Any]]:
        """Terminal receipts already recorded in the ledger, so every stop decision can be
        replayed from the ledger in order (``report``)."""
        return [r for r in self.store.terminals() if r["call_id"] in self.ledgered]

    def _spec(self, call_id: str, message: str = "") -> CallSpec:
        phase, entry = self.entries[call_id]
        role = "review" if phase == "review" else "judge"
        validate = validate_reviewer if role == "review" else (lambda b: validate_judge(b, []))
        return CallSpec(call_id, role, entry["family"], entry["artifact_id"], entry["repeat"], True,
                        message, validate)

    def _terminal(self, receipt: Mapping[str, Any]) -> None:
        write_terminal(self.store, receipt)
        self._ledger_terminal(receipt["call_id"])

    def _ledger_terminal(self, call_id: str) -> None:
        self.ledger.append("terminal", call_id, receipt_sha(self.store, call_id), utc_text(self.clock.now()))
        self.ledgered.add(call_id)

    def evaluate(self) -> None:
        receipts = self.receipts()
        breaches, _ = _stop_evidence(self.private, set(self.order), receipts, self.lanes)
        for row in breaches:
            key = sha256_text(J(row))
            if key not in self.seen_breaches:
                self.seen_breaches.add(key)
                self.ledger.append("breach", row["call_id"], key, utc_text(self.clock.now()))
        validity = an.validity(receipts, self.m, breaches)
        if validity["invalid"] and not self.invalid:
            self.ledger.append("invalid", None, None, utc_text(self.clock.now()))
            self.invalid = True
        if validity["integrity_breaches"]:
            # A worker may persist an abort as soon as it observes this signal.
            self.integrity = True
            self.control.abort.set()

    def _close_family(self, family: str, code: str, first_call: str, *, recorded: bool = False) -> None:
        incident = incident_id(family, first_call, code)
        self.closed[family] = (code, incident)
        if not recorded:
            self.ledger.append("closure", first_call, sha256_text(J([family, code])), utc_text(self.clock.now()))
        for call_id in self.order:
            phase, entry = self.entries[call_id]
            if entry["family"] != family or self.store.started(call_id) or self.store.terminal(call_id):
                continue
            self._terminal(nondispatch_receipt(self._spec(call_id), code, "infrastructure", incident,
                                               self.clock))
        self.evaluate()

    def _nondispatch(self, call_id: str) -> bool:
        """Charge a slot that must not start. Returns True when it was charged."""
        family = self.entries[call_id][1]["family"]
        if self.store.terminal(call_id) is not None:
            return True
        self.evaluate()
        if self.invalid or self.integrity:
            self._terminal(nondispatch_receipt(self._spec(call_id), "aborted_after_invalid",
                                               "administrative",
                                               incident_id(family, call_id, "aborted_after_invalid"),
                                               self.clock))
            return True
        if family in self.closed:
            code, incident = self.closed[family]
            self._terminal(nondispatch_receipt(self._spec(call_id), code, "infrastructure", incident,
                                               self.clock))
            self.evaluate()
            return True
        return False

    # -- messages --------------------------------------------------------------

    def review_message(self, artifact: str) -> tuple[str, list[str]]:
        directory = self.private / "candidates" / artifact
        message = (directory / "reviewer-message.txt").read_text(encoding="utf-8")
        material = (directory / "material.txt").read_text(encoding="utf-8")
        integrity = []
        frozen_material = self.enrollment["private_inventory"][f"candidates/{artifact}/material.txt"]
        if sha256_text(material) != frozen_material["sha256"]:
            integrity.append("packet_mismatch")
        else:
            try:
                if reviewer_message(material) != message:
                    integrity.append("packet_mismatch")
            except StudyError:
                integrity.append("packet_mismatch")
        frozen = self.enrollment["private_inventory"][f"candidates/{artifact}/reviewer-message.txt"]
        if sha256_text(message) != frozen["sha256"] and "packet_mismatch" not in integrity:
            integrity.append("packet_mismatch")
        return message, integrity

    def judge_message(self, artifact: str, family: str) -> tuple[str, list[str]]:
        blinding = load_json_file(self.private / "blinding" / f"{artifact}.json")
        material = (self.private / "candidates" / artifact / "material.txt").read_text(encoding="utf-8")
        key_doc = load_json_file(self.private / "keys" / f"{artifact}.json")
        card = mat.card_text(key_doc["card"])
        integrity = []
        frozen_material = self.enrollment["private_inventory"][f"candidates/{artifact}/material.txt"]
        if sha256_text(material) != frozen_material["sha256"]:
            integrity.append("packet_mismatch")
        if sha256_text(card) != load_json_file(
                self.enrollment_path.parent / "keys" / f"{artifact}.json")["card_sha256"]:
            integrity.append("integrity_failure")
        try:
            rendered = judge_message(material, card, blinding["blinded_findings"][family])
        except StudyError:
            if not integrity:
                raise
            rendered = material
        return rendered, integrity

    # -- waves -------------------------------------------------------------------

    def run_wave(self, wave: Sequence[Mapping[str, Any]], phase: str) -> None:
        """Offer starts in frozen order; check stop conditions and write each start receipt
        under one lock, so no slot starts after a stop has fired; process finished calls
        in monotonic-time, then call-ID order."""
        events: queue.Queue[_Event] = queue.Queue()
        threads = []
        self._finished = 0
        for entry in wave:
            call_id = entry["call_id"]
            if self.store.terminal(call_id) is not None or self.store.started(call_id):
                continue
            if phase == "review":
                message, integrity = self.review_message(entry["artifact_id"])
                spec = self._spec(call_id, message)
            else:
                message, integrity = self.judge_message(entry["artifact_id"], entry["family"])
                presented = load_json_file(self.private / "blinding" / f"{entry['artifact_id']}.json")["order"][entry["family"]]
                spec = self._spec(call_id, message)
                spec.validate = lambda b, p=presented: validate_judge(b, p)
            with self.lock:
                self._drain(events, block=False)
                if self._nondispatch(call_id):
                    continue
                now = self.clock.now()
                stamp = utc_text(now)
                if now >= SCORED_DEADLINE:
                    incident = incident_id(spec.family, call_id, "deadline")
                    self._terminal(nondispatch_receipt(spec, "deadline", "infrastructure", incident,
                                                       self.clock, end_utc=stamp))
                    self.evaluate()
                    continue
                start_utc = write_start(self.store, spec, self.lanes[spec.family], stamp)
                self.ledger.append("start", call_id, None, start_utc)
            thread = threading.Thread(target=self._dispatch, args=(spec, integrity, events))
            threads.append(thread)
            thread.start()
            if integrity:
                # Already known before launch. Finish the receipt before offering
                # another start, including when the worker fails to write its files.
                thread.join()
                self._drain(events, block=False)
        while self._finished < len(threads):
            self._drain(events, block=True)
        for thread in threads:
            thread.join()

    def _drain(self, events: "queue.Queue[_Event]", *, block: bool) -> None:
        batch: list[_Event] = []
        if block:
            batch.append(events.get())
        while True:
            try:
                batch.append(events.get_nowait())
            except queue.Empty:
                break
        if not batch:
            return
        with self.lock:
            for event in sorted(batch):
                self._finished += 1
                self._process(event)

    def _process(self, event: _Event) -> None:
        spec = event.spec
        if event.kind == "error":
            receipt = self.store.terminal(spec.call_id)
            if receipt is None:
                exc = event.payload
                self.errors.append(f"{spec.call_id}: {type(exc).__name__}: {exc}")
                receipt = worker_error_receipt(self.store, spec, self.lanes[spec.family], self.clock,
                                               event.integrity)
                write_terminal(self.store, receipt)
        else:
            receipt = event.payload.receipt
        if spec.call_id not in self.ledgered:
            self._ledger_terminal(spec.call_id)
        status = receipt["status"]
        if status in ("auth_failure", "quota_exhausted") and spec.family not in self.closed:
            self._close_family(spec.family, status, spec.call_id)
        self.evaluate()

    def _dispatch(self, spec: CallSpec, integrity: Sequence[str], events: "queue.Queue[_Event]") -> None:
        lane = self.lanes[spec.family]
        try:
            outcome = execute(self.store, spec, lane, clock=self.clock, control=self.control,
                              integrity=integrity, start_written=True,
                              timeout_seconds=CALL_TIMEOUT_SECONDS)
        except Exception as exc:  # noqa: BLE001 - every scheduled ID must end terminal
            events.put(_Event(self.clock.monotonic(), spec.call_id, "error", exc, spec, integrity))
            return
        ended = (outcome.raw.monotonic.get("ended") if outcome.raw is not None else None)
        events.put(_Event(ended if ended is not None else self.clock.monotonic(), spec.call_id,
                          "outcome", outcome, spec))

    def blind(self) -> None:
        directory = private_subdir(self.private, "blinding")
        for artifact in self.enrollment["artifacts"]:
            path = directory / f"{artifact}.json"
            if path.exists():
                continue
            write_json_file(path, blind_artifact(self.store, artifact, self.matcher))

    def _restore(self) -> None:
        """Reconcile worker writes and interrupted stop decisions before another start."""
        entries = self.ledger.verify()
        if not entries:
            self.ledger.append("open", None, None, utc_text(self.clock.now()))
        started = {row["call_id"] for row in entries if row["event"] == "start"}
        for start in sorted(self.store.starts(), key=lambda s: (s["start_utc"], s["call_id"])):
            cid = start["call_id"]
            if cid not in self.entries:
                raise StudyError("unscheduled start receipt", path=self.ledger.path)
            if cid not in started:
                self.ledger.append("start", cid, None, start["start_utc"])
        entries = self.ledger.verify()
        recover_interrupted(self.store, {c: self._spec(c) for c in self.order}, self.clock)
        receipts = {r["call_id"]: r for r in self.store.terminals()}
        if receipts.keys() - self.entries.keys():
            raise StudyError("unscheduled terminal receipt", path=self.ledger.path)
        breaches, closures = _stop_evidence(self.private, set(self.order), list(receipts.values()), self.lanes)
        receipts.update(closures)
        prior = replay_stops(entries, receipts, self.m, breaches, self.ledger.path)
        self.invalid = prior["invalid_at"] is not None
        self.seen_breaches = {e["sha256"] for e in entries if e["event"] == "breach"}
        restored = {row["family"] for row in prior["closures"]}

        # A worker persists terminal.json before the main thread appends its event.
        # A closure can also be interrupted between any two family charges.
        def completion(cid: str) -> tuple[float, str]:
            capture = self.store.call_dir(cid) / "capture.json"
            timing = load_json_file(capture).get("monotonic", {}) if capture.exists() else {}
            end = timing.get("ended")
            return (end if end is not None else float("inf"), cid)

        # Older runners could signal an abort before flushing invalid. Reconcile
        # the evidence first, even when a worker's completion time is missing.
        pending = sorted(receipts.keys() - self.ledgered, key=completion)
        aborts = []
        for cid in pending:
            if receipts[cid]["status"] == "aborted_after_invalid":
                aborts.append(cid)
            else:
                self._ledger_terminal(cid)
        if aborts:
            self.evaluate()
            if not self.invalid:
                raise StudyError("abort receipts without evidence of invalidation", path=self.ledger.path)
            for cid in aborts:
                self._ledger_terminal(cid)
        ordered = [e["call_id"] for e in entries if e["event"] == "terminal"] + pending
        for cid in ordered:
            row = receipts[cid]
            if row["status"] in ("auth_failure", "quota_exhausted") and row["family"] not in self.closed:
                self._close_family(row["family"], row["status"], cid, recorded=row["family"] in restored)
        self.evaluate()

    def run(self) -> dict[str, Any]:
        self.ledger.acquire()
        try:
            self._prepare()
            self._restore()
            for wave in self.schedule["review"]:
                self.run_wave(wave, "review")
            if not (self.invalid or self.integrity):
                self.blind()
            for wave in self.schedule["judge"]:
                if self.invalid or self.integrity:
                    for entry in wave:
                        with self.lock:
                            self._nondispatch(entry["call_id"])
                    continue
                self.run_wave(wave, "judge")
            status = {"terminal": all(self.store.terminal(c) for c in self.order),
                      "invalid": self.invalid, "integrity_breach": self.integrity,
                      "runner_errors": self.errors, "utc": utc_text(self.clock.now())}
            write_json_file(self.private / "score" / "status.json", status)
            self.ledger.append("status", None, sha256_text(J(status)), status["utc"])
            return status
        finally:
            self.ledger.release()


def blind_artifact(store: CallStore, artifact: str, matcher: Matcher) -> dict[str, Any]:
    slots: list[scoring.BlindSlot] = []
    for family in FAMILIES:
        for repeat in (1, 2):
            rid = review_id(artifact, family, repeat)
            receipt = store.terminal(rid)
            final = store.call_dir(rid) / "final.bin"
            if receipt is None or receipt["status"] != "valid" or not final.exists():
                continue
            validation = validate_reviewer(final.read_bytes())
            if not validation.valid:
                raise StudyError(f"review {rid} final does not re-validate", path=final)
            slots += scoring.blind_review_slots(rid, validation.value["findings"], matcher)
    presented = scoring.present(artifact, slots)
    return {
        "artifact_id": artifact,
        "slots": [{"slot_id": s.slot_id, "review_id": s.review_id, "rank": s.rank, "at": s.at,
                   "trigger": s.trigger, "failure": s.failure, "redaction_count": s.redaction_count,
                   "withheld": s.withheld, "withheld_reason": s.withheld_reason, "spans": s.spans,
                   "presented_id": s.presented_id} for s in slots],
        "items": presented["items"], "members": presented["members"], "order": presented["order"],
        "blinded_findings": presented["blinded_findings"],
    }


# ---------------------------------------------------------------------------
# report
# ---------------------------------------------------------------------------


def replay_stops(entries: Sequence[Mapping[str, Any]], receipts: Mapping[str, Mapping[str, Any]], m: int,
                 breaches: Sequence[Mapping[str, Any]], path: Path) -> dict[str, Any]:
    """Section 12 ``report``: reproduce the stopping decisions from the append-only ledger.

    Walks the ledger in order and checks that every start happened before any
    invalidation, on an open family and before the absolute deadline; that every
    recorded INVALID, closure and breach is justified by what preceded it; and that every
    nondispatch charge (``aborted_after_invalid``, a closure code, ``deadline``) was due
    when it was charged.
    """
    by_sha = {sha256_text(J(b)): b for b in breaches}
    so_far: list[Mapping[str, Any]] = []
    terminal_ids: set[str] = set()
    seen: list[Mapping[str, Any]] = []
    invalid = False
    closed: dict[str, str] = {}
    summary = {"starts": 0, "invalid_at": None, "closures": [], "aborted": 0, "deadline": 0}
    for entry in entries:
        event, call_id = entry["event"], entry["call_id"]

        def bad(message: str) -> StudyError:
            return StudyError(f"ledger entry {entry['seq']} ({event} {call_id}): {message}", path=path)

        if event == "breach":
            row = by_sha.get(entry["sha256"])
            if row is None:
                raise bad("the recorded breach is not in the breach file")
            seen.append(row)
        elif event == "invalid":
            if invalid:
                raise bad("duplicate invalidation")
            if not an.validity(so_far, m, seen)["invalid"]:
                raise bad("INVALID recorded before the receipts justify it")
            invalid = True
            summary["invalid_at"] = entry["seq"]
        elif event == "closure":
            first = receipts.get(call_id)
            if first is None or call_id not in terminal_ids:
                raise bad("closure names no earlier terminal receipt")
            family, code = first["family"], first["status"]
            if code not in ("auth_failure", "quota_exhausted") or entry["sha256"] != sha256_text(J([family, code])):
                raise bad("closure is not justified by an auth or quota failure")
            if family in closed:
                raise bad("duplicate family closure")
            closed[family] = code
            summary["closures"].append({"family": family, "code": code, "first_call": call_id})
        elif event == "start":
            receipt = receipts.get(call_id)
            if receipt is None:
                raise bad("a started call has no terminal receipt")
            if an.validity(so_far, m, seen)["invalid"]:
                raise bad("a call started after the cohort was invalid")
            if receipt["family"] in closed:
                raise bad("a call started on a closed family")
            if parse_utc(entry["utc"]) >= SCORED_DEADLINE:
                raise bad("a call started at or after the absolute deadline")
            summary["starts"] += 1
        elif event == "terminal":
            receipt = receipts[call_id]
            status = receipt["status"]
            if status == "aborted_after_invalid":
                if not invalid:
                    raise bad("aborted_after_invalid charged before any invalidation")
                summary["aborted"] += 1
            if not receipt["started"]:
                if status in ("auth_failure", "quota_exhausted") and closed.get(receipt["family"]) != status:
                    raise bad("closure code charged without the family's closure")
                if status == "deadline":
                    if receipt["end_utc"] is None or parse_utc(receipt["end_utc"]) < SCORED_DEADLINE:
                        raise bad("deadline charged before the absolute deadline")
                    summary["deadline"] += 1
                integrity = (status in ("packet_mismatch", "integrity_failure")
                             and receipt["class"] == "integrity_breach")
                if not integrity and status not in ("aborted_after_invalid", "auth_failure",
                                                    "quota_exhausted", "deadline", "runner_error"):
                    raise bad(f"unexpected nondispatch status {status}")
            so_far.append(receipt)
            terminal_ids.add(call_id)
    return summary


def released_receipts(receipts: Sequence[Mapping[str, Any]], order: Sequence[str],
                      breaches: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Terminal receipts as classified: Section 12 reclassifies a timeout streak
    ``clustered_timeout`` and a demonstrated breach takes its integrity code. The private
    receipts stay as written; the released row records ``reclassified_from``."""
    original = {r["call_id"]: r["status"] for r in receipts}
    released = an.reclassify_timeouts([dict(r) for r in receipts], order)
    by_id = {r["call_id"]: r for r in released}
    for breach in breaches:
        row = by_id[breach["call_id"]]
        row["status"], row["class"] = breach["code"], "integrity_breach"
    for row in released:
        if row["status"] != original[row["call_id"]]:
            row["reclassified_from"] = original[row["call_id"]]
            row["incident"] = incident_id(row["family"], row["call_id"], row["status"])
    return released


def report(*, enrollment_path: Path, private: Path, out: Path, routing_export: Path | None,
           clock: Clock, repo: Path = REPO_ROOT) -> tuple[dict[str, Any], int]:
    info = verify(enrollment_path=enrollment_path, private=private)
    enrollment, schedule = info["enrollment"], info["schedule"]
    store = CallStore(private / "score")
    order = scoring.schedule_ids(schedule)
    receipts = []
    for call_id in order:
        receipt = store.terminal(call_id)
        if receipt is None:
            raise StudyError(f"scheduled ID {call_id} has no terminal receipt",
                             path=store.terminal_path(call_id))
        receipts.append(receipt)
    terminal_ids = [entry["call_id"] for entry in info["entries"] if entry["event"] == "terminal"]
    if sorted(terminal_ids) != sorted(order):
        raise StudyError("expected exactly one ledger terminal per scheduled call, resume before reporting",
                         path=private / "score/ledger.jsonl")
    lane_map = load_lanes(Config({"lanes": load_json_file(private / "inputs/lanes-v0.json")}), FAMILIES)
    breaches, closures = _stop_evidence(private, set(order), receipts, lane_map)
    receipts = [closures.get(row["call_id"], row) for row in receipts]
    stops = replay_stops(info["entries"], {r["call_id"]: r for r in receipts}, enrollment["limits"]["m"],
                         breaches, private / "score" / "ledger.jsonl")
    released = released_receipts(receipts, order, breaches)
    by_id = {r["call_id"]: r for r in released}
    matcher = Matcher(load_json_file(private / "inputs/matcher-v0.json"))
    artifacts = []
    reviews: dict[tuple[str, str, int], an.ReviewRecord] = {}
    judge_valid: dict[tuple[str, str], bool] = {}
    judgment_rows = []
    for aid in enrollment["artifacts"]:
        candidate = load_json_file(private / "candidates" / aid / "candidate.json")
        key_doc = load_json_file(private / "keys" / f"{aid}.json")
        card = key_doc["card"]
        artifacts.append(an.Artifact(aid, candidate["author"], card["target"]["severity"],
                                     candidate["size_bucket"], candidate["detector_family"],
                                     candidate["sizes"]))
        # Reproduce the batch the judges saw before applying later exclusions to scores.
        recomputed = blind_artifact(store, aid, matcher)
        stored_path = private / "blinding" / f"{aid}.json"
        if stored_path.exists():
            if load_json_file(stored_path) != recomputed:
                raise StudyError("blinding does not reproduce from immutable inputs", path=stored_path)
        elif any(by_id[judge_id(aid, f)]["started"] for f in JUDGE_FAMILIES):
            raise StudyError("judges started without a stored blinding record", path=stored_path)
        anchors = set(candidate["anchors"])
        votes = {}
        for family in JUDGE_FAMILIES:
            jid = judge_id(aid, family)
            receipt = by_id[jid]
            final = store.call_dir(jid) / "final.bin"
            reply = None
            if receipt["status"] == "valid" and final.exists():
                checked = validate_judge(final.read_bytes(), recomputed["order"][family])
                if not checked.valid:
                    raise StudyError(f"judge {jid} final does not re-validate", path=final)
                reply = checked.value
            judge_valid[(aid, family)] = reply is not None
            votes[family] = scoring.judge_votes(reply, recomputed["items"], anchors, card)
        slot_rows = {s["slot_id"]: s for s in recomputed["slots"]}
        for family in FAMILIES:
            for repeat in (1, 2):
                rid = review_id(aid, family, repeat)
                receipt = by_id[rid]
                record = an.ReviewRecord(rid, aid, family, repeat, receipt["status"], receipt["class"],
                                         receipt["status"] == "valid", receipt["recognized"])
                reviews[(aid, family, repeat)] = record
                if not record.valid:
                    continue
                for rank in (1, 2):
                    sid = slot_id(rid, rank)
                    row = slot_rows.get(sid)
                    if row is None:
                        continue
                    pid = row["presented_id"]
                    g = None if votes["google"] is None or pid is None else votes["google"].get(pid)
                    o = None if votes["openai"] is None or pid is None else votes["openai"].get(pid)
                    combined = scoring.combined_state(row["withheld"], g, o)
                    record.slots.append(an.Slot(sid, rank, row["withheld"], g, o, combined))
                    judgment_rows.append({
                        "slot_id": sid, "review_id": rid, "artifact_id": aid, "rank": rank,
                        "at": row["at"], "trigger": None if row["withheld"] else row["trigger"],
                        "failure": None if row["withheld"] else row["failure"],
                        "redaction_count": row["redaction_count"], "withheld": row["withheld"],
                        "presented_id": pid, "google": g, "openai": o, "combined": combined})
    # Scores below use the locked vote decisions in ``judgment_rows`` and ``reviews``; the
    # released copy replaces only the evidence text (Section 11).
    released_votes, vote_redactions = release_votes(judgment_rows, matcher)
    cohort = an.Cohort(artifacts, list(enrollment["limits"]["authors"]), enrollment["limits"]["m"])
    data = an.Data(cohort, reviews, judge_valid)
    deviations: list[str] = []
    frozen_routing = enrollment["limits"].get("routing_inventory")
    if routing_export is None:
        reason = ("historical routing export unavailable" if not (frozen_routing or {}).get("files")
                  else "historical routing export not supplied to report")
        routing = reporting.routing_missing(frozen_routing, reason)
        deviations.append(f"{reason}: registered missing-coverage result")
    else:
        routing = reporting.routing_from_export(routing_export, frozen_routing)
    all_receipts = []
    for area in ("preflight", "keys", "score"):
        if (private / area).exists():
            all_receipts += CallStore(private / area).starts()
    usage = {"runner_attempts": cap.attempts_by_role(all_receipts),
             "off_runner_through_freeze": enrollment["off_runner_usage"]}
    usage_path = private / "inputs/off-runner-usage-report.json"
    if usage_path.exists():
        usage["off_runner_through_reporting"] = _validate_off_runner(load_input_json(usage_path), usage_path)
    else:
        usage["off_runner_through_reporting"] = None
        deviations.append("cumulative off-runner usage through reporting not supplied")
    result = reporting.compute_result(data, released, order, routing=routing, usage=usage,
                                      deviations=deviations, breaches=breaches, stops=stops,
                                      limitations=enrollment.get("limitations", []))
    out.mkdir(parents=True, exist_ok=True)
    write_jsonl_file(private_subdir(private, "blinding") / "vote-redactions-v0.jsonl", vote_redactions)
    write_jsonl_file(out / "calls-v0.jsonl", released, mode=0o644)
    write_jsonl_file(out / "judgments-v0.jsonl", released_votes, mode=0o644)
    write_jsonl_file(out / "routing-v0.jsonl", routing, mode=0o644)
    for aid in enrollment["artifacts"]:
        key_doc = load_json_file(private / "keys" / f"{aid}.json")
        write_json_file(out / "keys" / f"{aid}.card.json", key_doc["card"], mode=0o644)
        write_json_file(out / "keys" / f"{aid}.key.json", key_doc["draft"]["target"], mode=0o644)
    write_json_file(out / "result-v0.json", result, mode=0o644)
    markdown = reporting.render_markdown(result, reporting.registered_confounds(repo))
    atomic_write_bytes(out / "result-v0.md", markdown.encode("utf-8"), 0o644)
    return result, reporting.exit_code(result)


def sanitize_evidence(evidence: str, matcher: Matcher) -> tuple[str, list[dict[str, Any]], bool]:
    """Section 11, public copy only: "replace each frozen matcher span in the decoded
    evidence string with one ~ in the registered match order. If a second scan still finds
    a match, publish the empty string for that evidence."

    Returns (released evidence, redaction spans, second-scan match).
    """
    redacted, found = matcher.redact(evidence)
    spans = [{"start": m.start, "end": m.end, "pattern": m.pid} for m in found]
    residual = matcher.has_match(redacted)
    return ("" if residual else redacted), spans, residual


def release_votes(rows: Sequence[Mapping[str, Any]], matcher: Matcher) -> tuple[list[dict[str, Any]],
                                                                                list[dict[str, Any]]]:
    """Section 11 vote release. Labels and ``supported`` were read and computed from the
    original replies before redaction (``scoring.judge_votes``) and are preserved, as are
    the combined state and null votes; only each vote's ``evidence`` is replaced in the
    public copy. Returns (public rows, private redaction record): "Keep original evidence
    and redaction spans private." """
    public: list[dict[str, Any]] = []
    private_rows: list[dict[str, Any]] = []
    for row in rows:
        out = dict(row)
        for family in JUDGE_FAMILIES:
            vote = row[family]
            if vote is None:
                continue
            released, spans, residual = sanitize_evidence(vote["evidence"], matcher)
            out[family] = {**vote, "evidence": released}
            private_rows.append({"slot_id": row["slot_id"], "judge": family, "original": vote["evidence"],
                                 "released": released, "spans": spans, "second_scan_match": residual})
        public.append(out)
    return public, private_rows


_MATERIAL_PREFIX = re.compile(r"^([ON][1-9][0-9]*)(?: ([ON][1-9][0-9]*))? \| ")


def material_anchors(material: str) -> set[str]:
    """The anchor set of released reviewer material, from generated line prefixes only."""
    anchors: set[str] = set()
    for line in material.split("\n"):
        found = _MATERIAL_PREFIX.match(line)
        if found:
            anchors.update(a for a in found.groups() if a)
    return anchors


def released_scores(out: Path) -> dict[str, Any]:
    """Recompute the released scores from sanitized packets, assignments and votes
    (Section 12 fixture acceptance), checking each released key and card against its
    committed digest, every vote's support and every combined state."""
    enrollment = load_json_file(out / "enrollment-v0.json")
    frame = {r["artifact_id"]: r for r in load_jsonl_file(out / "frame-v0.jsonl") if r["artifact_id"]}
    schedule = load_json_file(out / "schedule-v0.json")
    judgments = load_jsonl_file(out / "judgments-v0.jsonl")
    assignment = {e["call_id"]: e for phase in ("review",) for wave in schedule[phase] for e in wave}
    context = {}
    artifacts = []
    for aid in enrollment["artifacts"]:
        card = load_json_file(out / "keys" / f"{aid}.card.json")
        key = load_json_file(out / "keys" / f"{aid}.key.json")
        commitments = load_json_file(out / "keys" / f"{aid}.json")
        if sha256_text(J(card)) != commitments["card_sha256"]:
            raise StudyError("released card does not match its commitment", path=out / "keys" / f"{aid}.card.json")
        if sha256_text(J(key)) != commitments["key_sha256"]:
            raise StudyError("released key does not match its commitment", path=out / "keys" / f"{aid}.key.json")
        anchors = material_anchors((out / "packets" / f"{aid}.material").read_text(encoding="utf-8"))
        context[aid] = (anchors, card, key)
        artifacts.append(an.Artifact(aid, frame[aid]["author"], key["severity"], frame[aid]["size_bucket"],
                                     frame[aid]["detector_family"], {}))
    reviews = {}
    for aid in enrollment["artifacts"]:
        for family in FAMILIES:
            for repeat in (1, 2):
                rid = review_id(aid, family, repeat)
                if assignment[rid]["artifact_id"] != aid or assignment[rid]["family"] != family:
                    raise StudyError(f"assignment of {rid} differs from the schedule", path=out / "schedule-v0.json")
                reviews[(aid, family, repeat)] = an.ReviewRecord(rid, aid, family, repeat, "", "", True, None)
    by_review = {r.review_id: r for r in reviews.values()}
    for row in judgments:
        anchors, card, key = context[row["artifact_id"]]
        card_ids = {e["id"] for e in card["evidence"]}
        key_anchors = set(key["primary"]) | set(key["equivalent"])
        for family in JUDGE_FAMILIES:
            vote = row[family]
            # Section 11: scores use the locked ``supported`` decision, computed from the
            # original reply. Released evidence that is nonempty and carries no ``~`` was not
            # redacted, so it is the original text and its support must recompute.
            verbatim = vote is not None and vote["evidence"] != "" and "~" not in vote["evidence"]
            if verbatim and scoring.vote_support(vote["label"], vote["evidence"], row["at"], anchors,
                                                 card_ids, key_anchors) != vote["supported"]:
                raise StudyError(f"released {family} vote support for {row['slot_id']} does not recompute",
                                 path=out / "judgments-v0.jsonl")
        combined = scoring.combined_state(row["withheld"], row["google"], row["openai"])
        if combined != row["combined"]:
            raise StudyError(f"released combined state for {row['slot_id']} does not recompute",
                             path=out / "judgments-v0.jsonl")
        by_review[row["review_id"]].slots.append(
            an.Slot(row["slot_id"], row["rank"], row["withheld"], row["google"], row["openai"], combined))
    data = an.Data(an.Cohort(artifacts, list(enrollment["limits"]["authors"]), enrollment["limits"]["m"]),
                   reviews, {})
    primary = an.contrast(data, "all_reviews", "foreign_minus_same", artifacts, an.y_primary,
                          with_interval=False)
    return {"primary": primary.estimate, "artifact_values": primary.artifact_values}


def released_primary(out: Path) -> float | None:
    """The primary estimate recomputed from released files alone."""
    return released_scores(out)["primary"]
