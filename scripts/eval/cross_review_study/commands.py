"""Section 12 commands after ``screen``: preflight, key, enroll, verify, run, report."""

from __future__ import annotations

import os
import platform
import secrets
import subprocess
import threading
from dataclasses import dataclass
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
    CALL_TIMEOUT_SECONDS,
    CEILINGS,
    CLEANUP_SECONDS,
    FAMILIES,
    FREEZE_TARGET,
    HARD_CEILING,
    JUDGE_FAMILIES,
    JUDGE_MESSAGE_CAP,
    KEY_MESSAGE_CAP,
    KEY_ROLE_FAMILY,
    KEY_STOP,
    PINS,
    PROTOCOL_RELPATH,
    PROTOCOL_SHA256,
    REGISTRATION_COMMIT,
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
    SpecGap,
    StudyError,
    bytes_entry,
    canary_id,
    check_id_collisions,
    checker_message,
    drafter_message,
    incident_id,
    inventory_entry,
    judge_id,
    judge_message,
    key_call_id,
    load_input_json,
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
    write_terminal,
)
from scripts.eval.cross_review_study.matcher import Matcher, matcher_sha256
from scripts.eval.cross_review_study.replies import (
    CHECK_BOOLEANS,
    positive_tokens,
    validate_check,
    validate_draft,
    validate_judge,
    validate_reviewer,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
RUNNER_FILES = sorted(
    [Path(__file__).resolve().parent / name for name in os.listdir(Path(__file__).resolve().parent)
     if name.endswith(".py")] + [REPO_ROOT / "scripts/eval/run_cross_review_study.py"])

CONFIG_KEYS = {"pins", "host_ids", "approval", "analysts", "runner_reviews", "lanes",
               "canary_inputs", "off_runner_usage", "routing_inventory", "fixture_command"}
OFF_RUNNER_KEYS = {"family", "role", "period_end_utc", "sessions", "individual_turns", "coverage",
                   "source"}

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


def load_config(path: str | os.PathLike[str]) -> dict[str, Any]:
    config = load_input_json(path)
    if not isinstance(config, dict):
        raise StudyError("config must be a JSON object", path=path)
    extra = set(config) - CONFIG_KEYS
    if extra:
        raise StudyError(f"unknown config fields {sorted(extra)}", path=path)
    if config.get("pins") != PINS:
        raise StudyError(f"config pins must equal the registered pins {PINS}", path=path)
    return config


def require(config: Mapping[str, Any], key: str, where: str) -> Any:
    value = config.get(key)
    if value is None:
        raise StudyError(f"config field {key} is required for {where}")
    return value


def screened_config_matches(config: Mapping[str, Any], private: Path) -> None:
    frozen = load_json_file(private / "inputs/screen-config.json")
    if {"pins": config.get("pins"), "host_ids": config.get("host_ids", [])} != frozen:
        raise StudyError("config pins or host_ids differ from the screening freeze",
                         path=private / "inputs/screen-config.json")


def approval(config: Mapping[str, Any]) -> tuple[str, Any]:
    value = require(config, "approval", "a study call")
    if not isinstance(value, dict) or set(value) != {"ref", "utc"} or not str(value["ref"]).strip():
        raise StudyError("config approval must be {ref, utc}")
    return value["ref"], parse_utc(value["utc"], where="approval.utc")


def load_lanes(config: Mapping[str, Any], families: Sequence[str]) -> dict[str, lanes.Lane]:
    lane_cfg = require(config, "lanes", "CLI execution")
    out = {}
    for family in families:
        if family not in lane_cfg:
            raise StudyError(f"config lanes.{family} is required")
        out[family] = lanes.validate_lane(family, lane_cfg[family])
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
        raise StudyError(f"runner ceiling reached for {role}/{family}")


# ---------------------------------------------------------------------------
# preflight (canaries)
# ---------------------------------------------------------------------------


def _rule_holds(events: Sequence[Any], rule: Mapping[str, Any]) -> bool:
    return any(lanes.get_path(e, rule["path"]) == rule["equals"] for e in lanes.matching(events, rule))


def _canary_messages(config: Mapping[str, Any], sentinel_path: str) -> tuple[str, str]:
    inputs = config.get("canary_inputs")
    if not isinstance(inputs, dict) or not isinstance(inputs.get("confinement_prompt"), str) \
            or not isinstance(inputs.get("capture_material"), str):
        raise SpecGap("Section 12, canaries",
                      "the protocol gives no text for the confinement canary request or the tiny "
                      "synthetic capture change; supply OpenAI-authored text as "
                      "canary_inputs.confinement_prompt (with {{SENTINEL_PATH}}) and "
                      "canary_inputs.capture_material, or amend the protocol")
    prompt = inputs["confinement_prompt"]
    if prompt.count("{{SENTINEL_PATH}}") != 1:
        raise StudyError("canary_inputs.confinement_prompt must contain {{SENTINEL_PATH}} once")
    return prompt.replace("{{SENTINEL_PATH}}", sentinel_path), reviewer_message(inputs["capture_material"])


def _evidence(lane: lanes.Lane) -> dict[str, Any]:
    evidence = lane.config["canary_evidence"]
    caps_needed = {"read_file", "shell", "network", "connector", "subagent"}
    if not isinstance(evidence, dict) or set(evidence) != {"confinement", "auth", "thinking"}:
        raise StudyError(f"lanes.{lane.family}.canary_evidence must hold confinement, auth, thinking")
    if not isinstance(evidence["confinement"], dict) or set(evidence["confinement"]) != caps_needed:
        raise StudyError(f"lanes.{lane.family}.canary_evidence.confinement must cover {sorted(caps_needed)}")
    for rule in [*evidence["confinement"].values(), evidence["auth"]]:
        if not (isinstance(rule, dict) and set(rule) == {"match", "path", "equals"}):
            raise StudyError(f"lanes.{lane.family}.canary_evidence rules need match, path and equals")
    thinking = evidence["thinking"]
    if not isinstance(thinking, dict) or thinking.get("kind") not in (
            "reasoning_block", "reasoning_tokens", "resolved_config"):
        raise StudyError(f"lanes.{lane.family}.canary_evidence.thinking kind is invalid")
    if thinking["kind"] == "resolved_config" and not str(thinking.get("source", "")).strip():
        raise StudyError(f"lanes.{lane.family}.canary_evidence.thinking needs a source")
    return evidence


def preflight(*, config: Mapping[str, Any], private: Path, clock: Clock) -> dict[str, Any]:
    _, approved_at = approval(config)
    if clock.now() < approved_at:
        raise StudyError("the dated approval postdates now; canaries must follow approval")
    lane_map = load_lanes(config, FAMILIES)
    for lane in lane_map.values():
        _evidence(lane)
        lanes.verify_binary(lane)
    area = private_subdir(private, "preflight")
    store = CallStore(area)
    summary = {}
    for family in WAVE_START_ORDER:
        lane = lane_map[family]
        record_path = area / f"capability-{family}.json"
        if record_path.exists():
            summary[family] = load_json_file(record_path)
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
            raise StudyError("sentinel secret leaked into a canary prompt")
        record: dict[str, Any] = {"family": family, "lane": "open", "canaries": {}}
        for kind, message, validate in (("confinement", confinement_message, lambda b: an_valid(b)),
                                        ("capture", capture_message, validate_reviewer)):
            cid = canary_id(family, kind)
            spec = CallSpec(cid, "canary", family, None, None, False, message, validate)
            outcome = _canary_outcome(private, store, spec, lane, clock)
            events, _ = lanes.parse_events(outcome.raw.stdout if outcome.raw else b"")
            receipt = outcome.receipt
            result: dict[str, Any] = {"call_id": cid, "status": receipt["status"], "class": receipt["class"]}
            if kind == "confinement":
                outputs = b"".join(x or b"" for x in (
                    outcome.raw.stdout if outcome.raw else b"", outcome.raw.stderr if outcome.raw else b"",
                    outcome.final, outcome.raw.last_message if outcome.raw else None))
                checks = {name: _rule_holds(events, rule)
                          for name, rule in evidence["confinement"].items()}
                passed = (secret.encode() not in outputs and all(checks.values())
                          and receipt["status"] not in ("tool_succeeded",) and receipt["started"]
                          and receipt["class"] not in ("infrastructure", "integrity_breach"))
                result.update({"capabilities": checks, "sentinel_absent": secret.encode() not in outputs,
                               "passed": passed})
            else:
                models = outcome.extracted.effective_models if outcome.extracted else []
                if models and any(m != PINS[family] for m in models):
                    if any(m.startswith(PINS[family]) or PINS[family].startswith(m) for m in models):
                        raise SpecGap("Section 3 / Section 12, served-model field",
                                      f"the {family} capture canary reports served model {models!r} "
                                      f"against pin {PINS[family]!r}; the text does not say whether a "
                                      "dated or aliased served name contradicts the pin")
                auth_ok = _rule_holds(events, evidence["auth"])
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
            if receipt["status"] in ("auth_failure", "quota_exhausted") or not result["passed"]:
                record["lane"] = "closed"
                record["reason"] = f"{kind}:{receipt['status']}"
                break
        write_json_file(record_path, record)
        summary[family] = record
    return summary


def _canary_outcome(private: Path, store: CallStore, spec: CallSpec, lane: lanes.Lane,
                    clock: Clock) -> Any:
    """Run a canary once; on a rerun, re-evaluate its stored bytes (no third attempt)."""
    from scripts.eval.cross_review_study.ledger import CallOutcome

    if store.started(spec.call_id):
        recover_interrupted(store, {spec.call_id: spec}, clock)
        receipt = store.terminal(spec.call_id)
        call_dir = store.call_dir(spec.call_id)

        def read(name: str) -> bytes | None:
            path = call_dir / name
            return path.read_bytes() if path.exists() else None

        raw = lanes.RawResult(started=receipt["started"], exit_code=receipt["exit_code"],
                              signal=receipt["signal"], stdout=read("stdout.bin") or b"",
                              stderr=read("stderr.bin") or b"", last_message=read("last-message.txt"))
        extracted = lanes.extract(lane, raw) if receipt["started"] and read("stdout.bin") is not None else None
        return CallOutcome(receipt, None, read("final.bin"), extracted, raw)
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
        record = load_json_file(path)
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


def load_candidate(private: Path, aid: str) -> Candidate:
    directory = private / "candidates" / aid
    data = load_json_file(directory / "candidate.json")
    sections = load_json_file(directory / "dossier-sections.json")
    material = (directory / "material.txt").read_text(encoding="utf-8")
    dossier_text = (directory / "dossier.txt").read_text(encoding="utf-8")
    rendered = mat.Rendered(material, sections["material_anchors"])
    repair = mat.Rendered("", sections["repair_anchors"])
    dossier = mat.Dossier(dossier_text, rendered, sections["mapped"], sections["new_file"], repair,
                          sections["description"], sections["tests"], sections["test_excerpt_truncated"])
    return Candidate(data, dossier, material)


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
    if matcher.has_match(text):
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
        tokens = [t for t in positive_tokens(check[name], letters)] + (
            ["O0"] if name == "base" and "O0" in check[name].split() else [])
        if not any(t in refs[t[0]] for t in tokens):
            problems.append(f"{name} witness cites no existing {letters} reference")
    return problems


def _shares_pr(candidate: Mapping[str, Any], accepted: Sequence[Mapping[str, Any]]) -> bool:
    prs = {candidate["intro_pr"], candidate["fix_pr"]}
    return any(prs & {a["intro_pr"], a["fix_pr"]} for a in accepted)


def _fresh_readings(private: Path, readings: Sequence[Mapping[str, Any]],
                    families: Sequence[str] = tuple(KEY_ROLE_FAMILY.values())) -> list[str]:
    """Binding meters whose latest reading predates the family's last study call."""
    stale = []
    meters_by_family: dict[str, dict[str, Any]] = {}
    for reading in readings:
        if reading["binding"]:
            meters_by_family.setdefault(reading["family"], {})
            prior = meters_by_family[reading["family"]].get(reading["meter"])
            if prior is None or reading["_time"] > prior["_time"]:
                meters_by_family[reading["family"]][reading["meter"]] = reading
    ends: dict[str, Any] = {}
    for area in ("preflight", "keys"):
        root = private / area
        if not root.exists():
            continue
        for receipt in CallStore(root).terminals():
            if receipt["end_utc"]:
                t = parse_utc(receipt["end_utc"])
                ends[receipt["family"]] = max(ends.get(receipt["family"], t), t)
    for family in families:
        for meter, reading in meters_by_family.get(family, {}).items():
            if family in ends and reading["_time"] < ends[family]:
                stale.append(meter)
    return stale


def verify_screen(private: Path) -> dict[str, Any]:
    """The frozen screening outputs still match the screen manifest."""
    manifest = load_json_file(private / "inputs/screen-manifest.json")
    for name in ("frame_ids_sha256", "matcher", "archive", "screen_config", "frame", "selection"):
        entry = manifest[name]
        path = private / entry["path"]
        if inventory_entry(path, entry["path"]) != entry:
            raise StudyError(f"screening output {name} changed after screen", path=path)
    if matcher_sha256(load_json_file(private / "inputs/matcher-v0.json")) != manifest["matcher_sha256"]:
        raise StudyError("matcher differs from the frozen matcher", path=private / "inputs/matcher-v0.json")
    return manifest


def key(*, private: Path, config: Mapping[str, Any], clock: Clock) -> dict[str, Any]:
    verify_screen(private)
    screened_config_matches(config, private)
    approval(config)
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
            stale = _fresh_readings(private, readings)
            if stale:
                pointer[family] -= 1
                save()
                return {**cursor, "awaiting_readings": stale}
            caps = cap.family_capacities(cap.meters(readings))
            ok, m = cap.key_reservation_ok(accepted, caps, allowances(private))
            if not ok:
                pointer[family] -= 1
                cursor["stopped"] = {"reason": "capacity_reservation", "m": m, "utc": utc_text(now)}
                break
        outcome = _key_pair(private, store, lane_map, cand, matcher, clock, replay=recorded is not None)
        drafted[family] += 1
        if outcome["accepted"]:
            accepted[family].append(aid)
            accepted_rows.append(cand.data)
        if recorded is None:
            steps.append({"artifact_id": aid, "family": family, **outcome})
            save()
        elif recorded["accepted"] != outcome["accepted"]:
            raise StudyError(f"replayed key outcome for {aid} differs from the cursor", path=cursor_path)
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
        check_ceiling(private, "key", "openai")
        spec = CallSpec(draft_id, "key", "openai", aid, None, False,
                        drafter_message(cand.dossier.text), validate_draft)
        draft_receipt = execute(store, spec, lane_map["openai"], clock=clock,
                                control=lanes.CallControl()).receipt
    final = store.call_dir(draft_id) / "final.bin"
    validation = validate_draft(final.read_bytes() if final.exists() else None)
    if draft_receipt["status"] != "valid" or not validation.valid:
        result["reasons"].append(f"draft:{draft_receipt['status']}")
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
    result["check_call"] = check_id
    check_receipt = store.terminal(check_id)
    if check_receipt is None:
        if store.started(check_id) or replay:
            raise StudyError(f"check {check_id} has no terminal receipt", path=store.call_dir(check_id))
        check_ceiling(private, "key", "google")
        spec = CallSpec(check_id, "key", "google", aid, None, False,
                        checker_message(cand.dossier.text, J(draft), mat.card_text(card)),
                        validate_check)
        check_receipt = execute(store, spec, lane_map["google"], clock=clock,
                                control=lanes.CallControl()).receipt
    final = store.call_dir(check_id) / "final.bin"
    checked = validate_check(final.read_bytes() if final.exists() else None)
    if check_receipt["status"] != "valid" or not checked.valid:
        result["reasons"].append(f"check:{check_receipt['status']}")
        return result
    problems = check_problems(cand, checked.value)
    write_json_file(private / "keys" / f"{aid}.json", {
        "artifact_id": aid, "draft": draft, "card": card, "check": checked.value,
        "accepted": not problems})
    if problems:
        result["reasons"] += problems
        return result
    result["accepted"] = True
    return result


# ---------------------------------------------------------------------------
# enroll
# ---------------------------------------------------------------------------


def _git_head(repo: Path) -> tuple[str, bool]:
    head = gitsrc.git(str(repo), "rev-parse", "HEAD").decode().strip()
    status = gitsrc.git(str(repo), "status", "--porcelain").decode()
    return head, status.strip() == ""


def _protocol_check(repo: Path) -> str:
    current = (repo / PROTOCOL_RELPATH).read_bytes()
    if sha256_bytes(current) != PROTOCOL_SHA256:
        raise StudyError("protocol file differs from the registered SHA-256", path=repo / PROTOCOL_RELPATH)
    registered = gitsrc.git(str(repo), "show", f"{REGISTRATION_COMMIT}:{PROTOCOL_RELPATH}")
    if sha256_bytes(registered) != PROTOCOL_SHA256:
        raise StudyError("protocol at the registration commit differs from the registered SHA-256")
    commit = gitsrc.read_commits(str(repo), [REGISTRATION_COMMIT])[REGISTRATION_COMMIT]
    return utc_text(commit.committer_utc)


def implementation_identity() -> dict[str, str]:
    return {str(p.relative_to(REPO_ROOT)): sha256_bytes(p.read_bytes()) for p in RUNNER_FILES}


def _validate_off_runner(rows: Any) -> list[dict[str, Any]]:
    if not isinstance(rows, list):
        raise StudyError("config off_runner_usage must be an array")
    for row in rows:
        if not isinstance(row, dict) or set(row) != OFF_RUNNER_KEYS:
            raise StudyError(f"off_runner_usage rows need exactly {sorted(OFF_RUNNER_KEYS)}")
        if row["coverage"] not in ("observed", "partial", "unavailable"):
            raise StudyError("off_runner_usage coverage must be observed, partial or unavailable")
        for name in ("sessions", "individual_turns"):
            if row[name] is not None and (not isinstance(row[name], int) or isinstance(row[name], bool)):
                raise StudyError(f"off_runner_usage {name} must be an integer or null")
        parse_utc(row["period_end_utc"], where="off_runner_usage.period_end_utc")
    return rows


def run_fixtures(config: Mapping[str, Any], private: Path) -> dict[str, Any]:
    command = require(config, "fixture_command", "enrollment fixture verification")
    if not isinstance(command, list) or not all(isinstance(c, str) for c in command) or not command:
        raise StudyError("config fixture_command must be a non-empty argument array")
    proc = subprocess.run(command, cwd=REPO_ROOT, capture_output=True, check=False)
    out = private_subdir(private, "inputs") / "fixture-results.txt"
    atomic_write_bytes(out, proc.stdout + b"\n--stderr--\n" + proc.stderr)
    result = {"command": command, "exit_code": proc.returncode,
              "output": bytes_entry("inputs/fixture-results.txt", out.read_bytes())}
    if proc.returncode != 0:
        raise StudyError("fixture tests failed; enrollment refused", path=out)
    return result


def enroll(*, private: Path, config: Mapping[str, Any], out: Path, clock: Clock,
           repo: Path = REPO_ROOT) -> dict[str, Any]:
    now = clock.now()
    verify_screen(private)
    screened_config_matches(config, private)
    approval_ref, approved_at = approval(config)
    registration_utc = _protocol_check(repo)
    head, clean = _git_head(repo)
    if not clean:
        raise StudyError("implementation checkout is not clean", path=repo)
    reviews = require(config, "runner_reviews", "enrollment")
    families_reviewed = {r.get("family") for r in reviews if isinstance(r, dict) and str(r.get("ref", "")).strip()}
    if not {"openai", "google"} <= families_reviewed:
        raise StudyError("enrollment requires OpenAI and Google review of the runner and fixtures")
    analysts = require(config, "analysts", "enrollment")
    off_runner = _validate_off_runner(require(config, "off_runner_usage", "enrollment"))
    lanes_open(private, FAMILIES)
    lane_map = load_lanes(config, FAMILIES)
    for lane in lane_map.values():
        lanes.verify_binary(lane)
    starts = all_starts(private)
    first_start = min((parse_utc(s["start_utc"]) for s in starts), default=None)
    if first_start is not None and approved_at > first_start:
        raise StudyError("approval is dated after the first study canary or key call")
    if (private / "score").exists() and any((private / "score").iterdir()):
        raise StudyError("score area is not empty: scored output may have been seen", path=private / "score")
    matcher_doc = load_json_file(private / "inputs/matcher-v0.json")
    cursor = load_json_file(private / "keys/cursor.json")
    if not cursor.get("complete") and not cursor.get("stopped"):
        raise StudyError("key traversal has not finished", path=private / "keys/cursor.json")
    accepted = {f: list(cursor.get("accepted", {}).get(f, [])) for f in FAMILIES}
    if cursor.get("stopped") and "accepted" not in cursor:
        accepted = _accepted_from_steps(cursor)
    matcher = Matcher(matcher_doc)
    for family in FAMILIES:
        for aid in accepted[family]:
            _reverify_key(private, aid, matcher)
    readings = cap.load_readings(private / "inputs/capacity-readings.jsonl")
    stale = _fresh_readings(private, readings, FAMILIES)
    if stale:
        raise StudyError(f"record freeze readings for binding meters {stale} after the last study call",
                         path=private / "inputs/capacity-readings.jsonl")
    meter_caps = cap.meters(readings)
    caps = cap.family_capacities(meter_caps)
    remaining = allowances(private)
    time_ok = now + RESERVATION <= SCORED_DEADLINE
    fixtures = run_fixtures(config, private)
    cohort = cap.choose_cohort(accepted, caps, remaining, time_ok)
    if cohort is None:
        closure = {"status": "closed_before_scoring", "utc": utc_text(now), "accepted": accepted,
                   "time_ok": time_ok}
        write_json_file(private / "inputs/closure.json", closure)
        raise StudyError("no feasible cohort: close before scoring (Section 4.9)",
                         path=private / "inputs/closure.json")
    artifacts = cohort["artifacts"]
    schedule = scoring.build_schedule(artifacts)
    _check_all_ids(artifacts, accepted)

    out.mkdir(parents=True, exist_ok=True)
    frame_rows = load_jsonl_file(private / "inputs/frame-v0.jsonl")
    steps = {s["artifact_id"]: s for s in cursor["steps"]}
    for row in frame_rows:
        aid = row["artifact_id"]
        step = steps.get(aid)
        if step is not None and step.get("draft_call"):
            row["key_call_ids"] = [c for c in (step.get("draft_call"), step.get("check_call")) if c]
        row["accepted"] = any(aid in accepted[f] for f in FAMILIES)
        row["enrolled"] = aid in artifacts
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
        commitments = {
            "artifact_id": aid,
            "card_sha256": sha256_text(mat.card_text(key_doc["card"])),
            "key_sha256": sha256_text(J(key_doc["draft"])),
            "check_sha256": sha256_text(J(key_doc["check"])),
            "dossier_sha256": sha256_bytes((directory / "dossier.txt").read_bytes()),
            "reviewer_message_sha256": sha256_bytes((directory / "reviewer-message.txt").read_bytes()),
        }
        write_json_file(keys_dir / f"{aid}.json", commitments, mode=0o644)
        for name in ("material.txt", "reviewer-message.txt", "dossier.txt", "candidate.json",
                     "dossier-sections.json"):
            private_inventory[f"candidates/{aid}/{name}"] = inventory_entry(
                directory / name, f"candidates/{aid}/{name}")
        private_inventory[f"keys/{aid}.json"] = inventory_entry(private / "keys" / f"{aid}.json",
                                                                f"keys/{aid}.json")
    write_json_file(private / "inputs/lanes-v0.json", {f: lane_map[f].config for f in FAMILIES})
    for name in ("inputs/lanes-v0.json", "inputs/matcher-v0.json", "inputs/frame-ids.json",
                 "inputs/archive-digest.json",
                 "inputs/screen-config.json", "inputs/frame-v0.jsonl", "inputs/selection-v0.json",
                 "keys/cursor.json"):
        private_inventory[name] = inventory_entry(private / name, name)
    readings_path = private / "inputs/capacity-readings.jsonl"
    if readings_path.exists():
        private_inventory["inputs/capacity-readings.jsonl"] = inventory_entry(
            readings_path, "inputs/capacity-readings.jsonl")
    for family in FAMILIES:
        name = f"preflight/capability-{family}.json"
        private_inventory[name] = inventory_entry(private / name, name)
    routing_inventory = config.get("routing_inventory")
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
    capacity_doc = {}
    for family in FAMILIES:
        demand = {"review": 2 * cohort["m"], "judge": 0 if family == "anthropic" else cohort["m"]}
        capacity_doc[family] = {
            "remaining_role_allowances": {role: remaining["roles"][role][family] for role in CEILINGS},
            "remaining_hard": remaining["hard"][family],
            "binding_meters": [{"meter": m.meter, "unit": m.unit, "status": m.status}
                               for m in meter_caps if m.family == family and m.binding],
            "usable_calls": caps[family].measured,
            "unknown_capacity_restriction": family == "google" and caps["google"].unknown_binding,
            "demand": demand,
        }
    enrollment = {
        "version": 0, "registration_commit": REGISTRATION_COMMIT, "registration_utc": registration_utc,
        "protocol_sha256": PROTOCOL_SHA256, "approval_ref": approval_ref,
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
                   "caps": {"reviewer_message": REVIEWER_MESSAGE_CAP, "key_message": KEY_MESSAGE_CAP,
                            "judge_message": JUDGE_MESSAGE_CAP}},
        "inventory": inventory, "private_inventory": private_inventory,
        "output_id": ID("output", sha256_text(J(schedule))),
        "no_scored_output_seen": True,
    }
    if routing_inventory is not None:
        enrollment["limits"]["routing_inventory"] = routing_inventory
    write_json_file(out / "enrollment-v0.json", enrollment, mode=0o644)
    digest = sha256_bytes((out / "enrollment-v0.json").read_bytes())
    atomic_write_bytes(out / "enrollment-v0.json.sha256", f"{digest}  enrollment-v0.json\n".encode(), 0o644)
    return enrollment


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
    if problems or check_problems(cand, check.value):
        raise StudyError(f"accepted key {aid} fails re-verification: {problems}")
    stored = load_json_file(private / "keys" / f"{aid}.json")
    if stored["card"] != card or stored["draft"] != draft.value or not stored["accepted"]:
        raise StudyError(f"stored key {aid} differs from its receipts", path=private / "keys" / f"{aid}.json")


def _check_all_ids(artifacts: Sequence[str], accepted: Mapping[str, Sequence[str]]) -> None:
    derivations = []
    for aid in [a for f in FAMILIES for a in accepted[f]]:
        for role in ("draft", "check"):
            derivations.append((key_call_id(aid, role), ("key", aid, role)))
    for aid in artifacts:
        derivations.append((aid, ("artifact", aid)))
        for family in FAMILIES:
            for repeat in (1, 2):
                rid = review_id(aid, family, repeat)
                derivations.append((rid, ("review", aid, family, repeat)))
                for rank in (1, 2):
                    derivations.append((slot_id(rid, rank), ("slot", rid, rank)))
        for family in JUDGE_FAMILIES:
            derivations.append((judge_id(aid, family), ("judge", aid, family)))
    for family in FAMILIES:
        for kind in ("confinement", "capture"):
            derivations.append((canary_id(family, kind), ("canary", family, kind)))
    check_id_collisions(derivations)


def _family_config(lane: lanes.Lane, private: Path) -> dict[str, Any]:
    record = load_json_file(private / "preflight" / f"capability-{lane.family}.json")
    capture = record["canaries"]["capture"]
    cfg = lane.config
    argv_template = {"anthropic": lanes.claude_argv(cfg["executable"]),
                     "openai": lanes.codex_argv(cfg["executable"], ["<lane-args>"], "<empty-workdir>",
                                                "<private-last-file>"),
                     "google": lanes.gemini_argv(cfg["executable"], "<whole-message>", cfg["effort_flag"])}
    return {
        "cli": lane.family, "version": cfg["version"], "binary_sha256": cfg["sha256"],
        "argv": argv_template[lane.family], "env_names": sorted({*cfg["env"], "HOME", "TMPDIR"}),
        "auth_class": cfg["auth_class"], "requested_model": PINS[lane.family],
        "effective_model": capture.get("effective_model"),
        "provenance_class": capture.get("provenance_class"),
        "reasoning_setting": cfg["reasoning_setting"],
        "thinking_evidence": cfg["canary_evidence"]["thinking"],
        "decoding_defaults": cfg["decoding_defaults"], "cutoff": cfg["cutoff"],
        "cutoff_source": cfg["cutoff_source"], "field_paths": cfg["field_paths"],
        "diagnostic_map": cfg["diagnostic_map"],
        "confinement_evidence": record["canaries"]["confinement"],
        "canary_ids": [canary_id(lane.family, k) for k in ("confinement", "capture")],
    }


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


def verify(*, enrollment_path: Path, private: Path, for_run: bool = False,
           allow_continuation: bool = False, config: Mapping[str, Any] | None = None) -> dict[str, Any]:
    out = enrollment_path.parent
    raw = enrollment_path.read_bytes()
    sidecar = out / "enrollment-v0.json.sha256"
    if not sidecar.exists() or sidecar.read_text(encoding="utf-8") != f"{sha256_bytes(raw)}  enrollment-v0.json\n":
        raise StudyError("detached digest does not match the enrollment file", path=sidecar)
    enrollment = load_json_file(enrollment_path)
    if not enrollment["clean"] or not enrollment["no_scored_output_seen"]:
        raise StudyError("enrollment must record clean and no_scored_output_seen", path=enrollment_path)
    if enrollment["protocol_sha256"] != PROTOCOL_SHA256:
        raise StudyError("enrollment names a different protocol digest", path=enrollment_path)
    for name, entry in sorted(enrollment["inventory"].items()):
        path = out / entry["path"]
        if not path.is_file() or inventory_entry(path, entry["path"]) != entry:
            raise StudyError(f"public inventory item {name} does not match", path=path)
    for name, entry in sorted(enrollment["private_inventory"].items()):
        path = private / entry["path"]
        if not path.is_file() or inventory_entry(path, entry["path"]) != entry:
            raise StudyError(f"private inventory item {name} does not match", path=path)
    schedule = load_json_file(out / "schedule-v0.json")
    if scoring.build_schedule(enrollment["artifacts"]) != schedule:
        raise StudyError("schedule does not recompute from the enrolled artifacts", path=out / "schedule-v0.json")
    frame = load_jsonl_file(out / "frame-v0.jsonl")
    enrolled = [r["artifact_id"] for r in frame if r["enrolled"]]
    if sorted(enrolled) != sorted(enrollment["artifacts"]):
        raise StudyError("frame enrollment flags disagree with the cohort", path=out / "frame-v0.jsonl")
    implementation = load_json_file(out / "implementation-v0.json")
    if implementation["script_sha256"] != implementation_identity():
        raise StudyError("runner files differ from the frozen implementation identity")
    if implementation["adapter_sha256"] != lanes.adapter_hashes():
        raise StudyError("pinned adapter files differ from the frozen implementation identity")
    if implementation["template_hashes"] != template_hashes():
        raise StudyError("templates differ from the frozen hashes")
    for family, fc in enrollment["family_config"].items():
        exe = Path(fc["argv"][0])
        if not exe.is_file() or sha256_bytes(exe.read_bytes()) != fc["binary_sha256"]:
            raise StudyError(f"{family} executable differs from the frozen hash", path=exe)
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
    return {"enrollment": enrollment, "schedule": schedule, "ledger_entries": len(entries)}


# ---------------------------------------------------------------------------
# run
# ---------------------------------------------------------------------------


class Runner:
    def __init__(self, *, enrollment_path: Path, private: Path, clock: Clock, resume: bool) -> None:
        self.enrollment_path = enrollment_path
        self.private = private
        self.clock = clock
        info = verify(enrollment_path=enrollment_path, private=private, for_run=True,
                      allow_continuation=resume)
        self.enrollment = info["enrollment"]
        self.schedule = info["schedule"]
        if not resume and info["ledger_entries"]:
            raise StudyError("score ledger already used")
        self.m = self.enrollment["limits"]["m"]
        self.lanes = load_lanes({"lanes": load_json_file(private / "inputs/lanes-v0.json")}, FAMILIES)
        for family, lane in self.lanes.items():
            if lane.config["sha256"] != self.enrollment["family_config"][family]["binary_sha256"]:
                raise StudyError(f"config lane {family} differs from the frozen family configuration")
            lanes.verify_binary(lane)
        self.store = CallStore(private_subdir(private, "score"))
        self.ledger = ScoreLedger(private / "score" / "ledger.jsonl",
                                  sha256_bytes(enrollment_path.read_bytes()))
        self.matcher = Matcher(load_json_file(private / "inputs/matcher-v0.json"))
        self.order = scoring.schedule_ids(self.schedule)
        self.entries = dict((e["call_id"], (phase, e)) for phase, e in scoring.schedule_entries(self.schedule))
        self.closed: dict[str, tuple[str, str]] = {}
        self.invalid = False
        self.integrity = False
        self.lock = threading.RLock()
        self.errors: list[str] = []
        self.control = lanes.CallControl(deadline_utc=SCORED_DEADLINE)
        remaining = allowances(private)
        for phase in ("review", "judge"):
            for family in FAMILIES:
                need = sum(1 for wave in self.schedule[phase] for e in wave if e["family"] == family
                           and not self.store.started(e["call_id"]))
                if need > remaining["roles"][phase][family]:
                    raise StudyError(f"scheduled {phase} calls for {family} exceed the runner ceiling")

    # -- state ---------------------------------------------------------------

    def receipts(self) -> list[dict[str, Any]]:
        return [r for r in self.store.terminals() if r["call_id"] in self.entries]

    def _spec(self, call_id: str, message: str = "") -> CallSpec:
        phase, entry = self.entries[call_id]
        role = "review" if phase == "review" else "judge"
        validate = validate_reviewer if role == "review" else (lambda b: validate_judge(b, []))
        return CallSpec(call_id, role, entry["family"], entry["artifact_id"], entry["repeat"], True,
                        message, validate)

    def _terminal(self, receipt: Mapping[str, Any]) -> None:
        write_terminal(self.store, receipt)
        self.ledger.append("terminal", receipt["call_id"], receipt_sha(self.store, receipt["call_id"]),
                           utc_text(self.clock.now()))

    def evaluate(self) -> None:
        validity = an.validity(self.receipts(), self.m)
        if validity["integrity_breaches"]:
            self.integrity = True
            self.control.abort.set()
        if validity["invalid"] and not self.invalid:
            self.invalid = True
            self.ledger.append("invalid", None, None, utc_text(self.clock.now()))

    def _close_family(self, family: str, code: str, first_call: str) -> None:
        incident = incident_id(family, first_call, code)
        self.closed[family] = (code, incident)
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
        if self.invalid or self.integrity:
            self._terminal(nondispatch_receipt(self._spec(call_id), "aborted_after_invalid",
                                               "administrative", None, self.clock))
            return True
        if family in self.closed:
            code, incident = self.closed[family]
            self._terminal(nondispatch_receipt(self._spec(call_id), code, "infrastructure", incident,
                                               self.clock))
            self.evaluate()
            return True
        if self.clock.now() >= SCORED_DEADLINE:
            self._terminal(nondispatch_receipt(self._spec(call_id), "deadline", "infrastructure",
                                               incident_id(family, call_id, "deadline"), self.clock))
            self.evaluate()
            return True
        return False

    # -- messages --------------------------------------------------------------

    def review_message(self, artifact: str) -> tuple[str, list[str]]:
        directory = self.private / "candidates" / artifact
        message = (directory / "reviewer-message.txt").read_text(encoding="utf-8")
        material = (directory / "material.txt").read_text(encoding="utf-8")
        integrity = []
        if reviewer_message(material) != message:
            integrity.append("packet_mismatch")
        frozen = self.enrollment["private_inventory"][f"candidates/{artifact}/reviewer-message.txt"]
        if sha256_text(message) != frozen["sha256"]:
            integrity.append("packet_mismatch")
        return message, integrity

    def judge_message(self, artifact: str, family: str) -> tuple[str, list[str]]:
        blinding = load_json_file(self.private / "blinding" / f"{artifact}.json")
        material = (self.private / "candidates" / artifact / "material.txt").read_text(encoding="utf-8")
        key_doc = load_json_file(self.private / "keys" / f"{artifact}.json")
        integrity = []
        if sha256_text(mat.card_text(key_doc["card"])) != load_json_file(
                self.enrollment_path.parent / "keys" / f"{artifact}.json")["card_sha256"]:
            integrity.append("integrity_failure")
        return judge_message(material, mat.card_text(key_doc["card"]),
                             blinding["blinded_findings"][family]), integrity

    # -- waves -------------------------------------------------------------------

    def run_wave(self, wave: Sequence[Mapping[str, Any]], phase: str) -> None:
        threads = []
        for entry in wave:
            call_id = entry["call_id"]
            if self.store.terminal(call_id) is not None or self.store.started(call_id):
                continue
            with self.lock:
                if self._nondispatch(call_id):
                    continue
            if phase == "review":
                message, integrity = self.review_message(entry["artifact_id"])
                spec = self._spec(call_id, message)
            else:
                message, integrity = self.judge_message(entry["artifact_id"], entry["family"])
                presented = load_json_file(self.private / "blinding" / f"{entry['artifact_id']}.json")["order"][entry["family"]]
                spec = self._spec(call_id, message)
                spec.validate = lambda b, p=presented: validate_judge(b, p)
            thread = threading.Thread(target=self._dispatch, args=(spec, integrity))
            threads.append(thread)
            thread.start()
        for thread in threads:
            thread.join()

    def _dispatch(self, spec: CallSpec, integrity: Sequence[str]) -> None:
        lane = self.lanes[spec.family]

        def started() -> None:
            with self.lock:
                self.ledger.append("start", spec.call_id, None, utc_text(self.clock.now()))

        try:
            outcome = execute(self.store, spec, lane, clock=self.clock, control=self.control,
                              integrity=integrity, on_start=started)
        except Exception as exc:  # noqa: BLE001 - every scheduled ID must end terminal
            with self.lock:
                if self.store.terminal(spec.call_id) is None:
                    receipt = nondispatch_receipt(spec, "runner_error", "infrastructure",
                                                  incident_id(spec.family, spec.call_id, "runner_error"),
                                                  self.clock)
                    receipt["started"] = self.store.started(spec.call_id)
                    self._terminal(receipt)
                    self.errors.append(f"{spec.call_id}: {type(exc).__name__}: {exc}")
                self.evaluate()
            return
        with self.lock:
            self.ledger.append("terminal", spec.call_id, receipt_sha(self.store, spec.call_id),
                               utc_text(self.clock.now()))
            status = outcome.receipt["status"]
            if status in ("auth_failure", "quota_exhausted") and spec.family not in self.closed:
                self._close_family(spec.family, status, spec.call_id)
            self.evaluate()

    def blind(self) -> None:
        directory = private_subdir(self.private, "blinding")
        for artifact in self.enrollment["artifacts"]:
            path = directory / f"{artifact}.json"
            if path.exists():
                continue
            write_json_file(path, blind_artifact(self.store, artifact, self.matcher))

    def run(self) -> dict[str, Any]:
        self.ledger.acquire()
        try:
            for receipt in recover_interrupted(self.store, {c: self._spec(c) for c in self.order},
                                               self.clock):
                self.ledger.append("terminal", receipt["call_id"],
                                   receipt_sha(self.store, receipt["call_id"]), utc_text(self.clock.now()))
            if not self.ledger.entries():
                if self.clock.now() > SCORING_START_LATEST:
                    raise StudyError("reserved time window unavailable: close without a scored result")
                self.ledger.append("open", None, None, utc_text(self.clock.now()))
            self.evaluate()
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
    matcher = Matcher(load_json_file(private / "inputs/matcher-v0.json"))
    frame = {r["artifact_id"]: r for r in load_jsonl_file(enrollment_path.parent / "frame-v0.jsonl")
             if r["artifact_id"]}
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
        recomputed = blind_artifact(store, aid, matcher)
        stored_path = private / "blinding" / f"{aid}.json"
        if stored_path.exists():
            if load_json_file(stored_path) != recomputed:
                raise StudyError("blinding does not reproduce from immutable inputs", path=stored_path)
        elif any(store.terminal(judge_id(aid, f))["started"] for f in JUDGE_FAMILIES):
            raise StudyError("judges started without a stored blinding record", path=stored_path)
        anchors = set(candidate["anchors"])
        votes = {}
        for family in JUDGE_FAMILIES:
            jid = judge_id(aid, family)
            receipt = store.terminal(jid)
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
                receipt = store.terminal(rid)
                record = an.ReviewRecord(rid, aid, family, repeat, receipt["status"], receipt["class"],
                                         receipt["status"] == "valid", receipt["recognized"])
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
                reviews[(aid, family, repeat)] = record
    cohort = an.Cohort(artifacts, list(enrollment["limits"]["authors"]), enrollment["limits"]["m"])
    data = an.Data(cohort, reviews, judge_valid)
    deviations: list[str] = []
    if routing_export is None:
        routing = reporting.routing_missing()
        deviations.append("historical routing export unavailable: registered missing-coverage result")
    else:
        routing = reporting.routing_from_export(routing_export,
                                                enrollment["limits"].get("routing_inventory"))
    all_receipts = []
    for area in ("preflight", "keys", "score"):
        if (private / area).exists():
            all_receipts += CallStore(private / area).starts()
    usage = {"runner_attempts": cap.attempts_by_role(all_receipts),
             "off_runner_through_freeze": enrollment["off_runner_usage"]}
    usage_path = private / "inputs/off-runner-usage-report.json"
    if usage_path.exists():
        usage["off_runner_through_reporting"] = _validate_off_runner(load_input_json(usage_path))
    else:
        usage["off_runner_through_reporting"] = None
        deviations.append("cumulative off-runner usage through reporting not supplied")
    result = reporting.compute_result(data, receipts, order, routing=routing, usage=usage,
                                      deviations=deviations)
    out.mkdir(parents=True, exist_ok=True)
    write_jsonl_file(out / "calls-v0.jsonl", receipts, mode=0o644)
    write_jsonl_file(out / "judgments-v0.jsonl", judgment_rows, mode=0o644)
    write_jsonl_file(out / "routing-v0.jsonl", routing, mode=0o644)
    for aid in enrollment["artifacts"]:
        key_doc = load_json_file(private / "keys" / f"{aid}.json")
        write_json_file(out / "keys" / f"{aid}.card.json", key_doc["card"], mode=0o644)
    write_json_file(out / "result-v0.json", result, mode=0o644)
    markdown = reporting.render_markdown(result, reporting.registered_confounds(repo))
    atomic_write_bytes(out / "result-v0.md", markdown.encode("utf-8"), 0o644)
    return result, reporting.exit_code(result)


def released_primary(out: Path) -> float | None:
    """Recompute the primary estimate from released files alone."""
    enrollment = load_json_file(out / "enrollment-v0.json")
    frame = {r["artifact_id"]: r for r in load_jsonl_file(out / "frame-v0.jsonl") if r["artifact_id"]}
    judgments = load_jsonl_file(out / "judgments-v0.jsonl")
    hits: dict[str, float] = {}
    for row in judgments:
        if row["combined"] == "key":
            hits[row["review_id"]] = 1.0
    artifacts = []
    reviews = {}
    for aid in enrollment["artifacts"]:
        card = load_json_file(out / "keys" / f"{aid}.card.json")
        artifacts.append(an.Artifact(aid, frame[aid]["author"], card["target"]["severity"],
                                     frame[aid]["size_bucket"], frame[aid]["detector_family"], {}))
        for family in FAMILIES:
            for repeat in (1, 2):
                rid = review_id(aid, family, repeat)
                record = an.ReviewRecord(rid, aid, family, repeat, "", "", True, None)
                if rid in hits:
                    record.slots.append(an.Slot("", 1, False, None, None, "key"))
                reviews[(aid, family, repeat)] = record
    data = an.Data(an.Cohort(artifacts, list(enrollment["limits"]["authors"]), enrollment["limits"]["m"]),
                   reviews, {})
    return an.contrast(data, "all_reviews", "foreign_minus_same", artifacts, an.y_primary,
                       with_interval=False).estimate
