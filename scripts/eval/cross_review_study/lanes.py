"""CLI lanes: confinement, argument vectors, process control, capture and classification.

Section 12, "CLI execution and enrollment checks" and "Schedule, receipts, and
failures". Empirical CLI details (binary paths and hashes, environment
values, credential-store links, event field paths, diagnostic literals,
canary evidence) are not chosen here: they come from the analyst's frozen lane
configuration, and a missing value refuses before any call.

The pinned Codex and Antigravity adapter logic is loaded from the repository
files named by the protocol, by path, so the handler package (and its
dependencies) is not imported. Their SHA-256 values are part of the frozen
implementation identity.
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import shutil
import signal
import sys
import subprocess
import tempfile
import threading
from dataclasses import dataclass, field
from pathlib import Path
from types import ModuleType
from typing import Any, Callable, Mapping, Sequence

from scripts.eval.cross_review_study.core import (
    CALL_TIMEOUT_SECONDS,
    CLEANUP_SECONDS,
    ENV_ALLOWLIST,
    FAMILIES,
    PINS,
    PROJECT_MARKERS,
    Clock,
    StudyError,
    sha256_bytes,
)
from scripts.eval.cross_review_study.replies import Validation

REPO_ROOT = Path(__file__).resolve().parents[3]
ADAPTER_FILES = {
    "codex": REPO_ROOT / "src/mcp_handlers/support/codex_app_server_client.py",
    "antigravity": REPO_ROOT / "src/mcp_handlers/support/antigravity_cli_client.py",
    "claude": REPO_ROOT / "src/mcp_handlers/support/claude_cli_client.py",
}
_ADAPTERS: dict[str, ModuleType] = {}


def adapter(name: str) -> ModuleType:
    """Load a pinned adapter module from its repository file."""
    if name not in _ADAPTERS:
        path = ADAPTER_FILES[name]
        spec = importlib.util.spec_from_file_location(f"crs_pinned_{name}", path)
        if spec is None or spec.loader is None:
            raise StudyError("cannot load pinned adapter", path=path)
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        _ADAPTERS[name] = module
    return _ADAPTERS[name]


def adapter_hashes() -> dict[str, str]:
    return {name: sha256_bytes(path.read_bytes()) for name, path in sorted(ADAPTER_FILES.items())}


# ---------------------------------------------------------------------------
# Frozen lane configuration
# ---------------------------------------------------------------------------

DIAGNOSTIC_CODES = ("auth_failure", "quota_exhausted", "provider_outage", "model_refusal")
INTEGRITY_CODES = ("leakage", "tool_succeeded", "pin_mismatch", "packet_mismatch", "integrity_failure")
LANE_KEYS = {
    "executable", "sha256", "version", "env", "real_home", "credential_links", "sandbox_parent",
    "auth_class", "field_paths", "diagnostic_map", "effort_flag", "reasoning_setting",
    "decoding_defaults", "cutoff", "cutoff_source", "canary_evidence",
}
OPTIONAL_LANE_KEYS = {"extra_config"}
#: Section 12 tool-denial overrides always applied on the Codex lane in addition to
#: ``codex_app_server_client.lane_config_overrides`` (which disables apps, hooks,
#: browser_use, computer_use, in_app_browser, plugins and denies outside reads).
CODEX_STUDY_OVERRIDES = (
    'web_search="disabled"',
    "features.shell_tool=false",
    "features.unified_exec=false",
    "agents.enabled=false",
    "features.multi_agent=false",
    "features.multi_agent_v2=false",
    "features.view_image=false",
    "features.image_generation=false",
)
_CODEX_EXTRA_KEY_RE = re.compile(r"^[A-Za-z0-9_]+(?:\.[A-Za-z0-9_]+)*$")
_PROTECTED_CODEX_ROOTS = frozenset({
    "default_permissions", "permissions", "sandbox_mode", "sandbox_workspace_write",
    "approval_policy", "shell_environment_policy", "web_search", "agents", "mcp_servers",
})
_PROTECTED_CODEX_STUDY_KEYS = frozenset(o.split("=", 1)[0] for o in CODEX_STUDY_OVERRIDES)
FIELD_PATH_KEYS = {"final", "completion", "effective_model", "usage", "finish_reason",
                   "tool_events", "reasoning"}
USAGE_KEYS = ("input", "output", "cache", "reasoning", "total", "native")


@dataclass
class Lane:
    family: str
    config: dict[str, Any]

    @property
    def executable(self) -> str:
        return self.config["executable"]


def _is_spec(value: Any, *, needs_path: bool = True) -> bool:
    if value is None:
        return True
    if not isinstance(value, dict):
        return False
    match = value.get("match", [])
    if not isinstance(match, list) or not all(
            isinstance(m, list) and len(m) == 2 and isinstance(m[0], list) for m in match):
        return False
    return not needs_path or isinstance(value.get("path"), list)


def _is_tool_event_rule(value: Any) -> bool:
    return (isinstance(value, dict) and _is_spec(value, needs_path=False)
            and isinstance(value.get("success"), dict)
            and isinstance(value["success"].get("path"), list)
            and "equals" in value["success"])


def _tool_event_rules(value: Any) -> list[dict[str, Any]]:
    if value is None:
        return []
    if isinstance(value, dict):
        return [value]
    return list(value)


def validate_lane(family: str, config: Any) -> Lane:
    """Refuse an incomplete or malformed frozen lane configuration."""
    where = f"lanes.{family}"
    if family not in FAMILIES:
        raise StudyError(f"{where}: unknown family")
    if not isinstance(config, dict):
        raise StudyError(f"{where}: fields must be exactly {sorted(LANE_KEYS)}")
    missing = LANE_KEYS - set(config)
    extra_keys = set(config) - LANE_KEYS - OPTIONAL_LANE_KEYS
    if missing or extra_keys:
        raise StudyError(f"{where}: fields must be exactly {sorted(LANE_KEYS)} "
                         f"(optional for openai: {sorted(OPTIONAL_LANE_KEYS)})")
    extra_config = config.get("extra_config")
    if extra_config is not None:
        if family != "openai":
            raise StudyError(f"{where}.extra_config is only allowed on openai")
        if not isinstance(extra_config, list):
            raise StudyError(f"{where}.extra_config must be an array of key=value TOML overrides")
        disabled_features = frozenset(
            f"features.{name}" for name in getattr(adapter("codex"), "_DISABLED_FEATURES", ())
        )
        protected_keys = _PROTECTED_CODEX_STUDY_KEYS | disabled_features
        for item in extra_config:
            if not isinstance(item, str) or "=" not in item or "\n" in item or "\r" in item:
                raise StudyError(f"{where}.extra_config must be an array of key=value TOML overrides")
            key = item.split("=", 1)[0]
            if not _CODEX_EXTRA_KEY_RE.fullmatch(key):
                raise StudyError(f"{where}.extra_config key {key!r} must be a bare dotted identifier")
            root = key.split(".", 1)[0]
            if key == "features" or root in _PROTECTED_CODEX_ROOTS or key in protected_keys:
                raise StudyError(f"{where}.extra_config cannot override protected key {key!r}")
    exe = config["executable"]
    if not isinstance(exe, str) or not os.path.isabs(exe):
        raise StudyError(f"{where}.executable must be an absolute path")
    env = config["env"]
    if not isinstance(env, dict) or not set(env) <= set(ENV_ALLOWLIST) - {"HOME", "TMPDIR"} \
            or not all(isinstance(v, str) for v in env.values()):
        raise StudyError(f"{where}.env may hold only allowlisted names other than HOME and TMPDIR")
    if "PATH" not in env:
        raise StudyError(f"{where}.env must freeze PATH")
    links = config["credential_links"]
    if not isinstance(links, list) or not all(isinstance(x, str) and x and not os.path.isabs(x)
                                              and ".." not in Path(x).parts for x in links):
        raise StudyError(f"{where}.credential_links must be relative paths under real_home")
    if family == "google" and links != ["Library/Keychains"]:
        raise StudyError(f"{where}.credential_links must be exactly ['Library/Keychains'] "
                         "(Section 12: link only Library/Keychains into the new home)")
    if links and not (isinstance(config["real_home"], str) and os.path.isabs(config["real_home"])):
        raise StudyError(f"{where}.real_home must be absolute when credential links are used")
    if not isinstance(config["sandbox_parent"], str) or not os.path.isabs(config["sandbox_parent"]):
        raise StudyError(f"{where}.sandbox_parent must be an absolute path")
    if not isinstance(config["effort_flag"], bool) or (family != "google" and config["effort_flag"]):
        raise StudyError(f"{where}.effort_flag must be a boolean and only Google may set it")
    paths = config["field_paths"]
    if not isinstance(paths, dict) or set(paths) != FIELD_PATH_KEYS:
        raise StudyError(f"{where}.field_paths must hold exactly {sorted(FIELD_PATH_KEYS)}")
    final = paths["final"]
    if family == "openai":
        if final != {"mode": "last_message_file"}:
            raise StudyError(f"{where}.field_paths.final must be the last-message file for Codex")
    elif not (isinstance(final, dict) and final.get("mode") in ("terminal", "deltas")
              and _is_spec(final)):
        raise StudyError(f"{where}.field_paths.final must name a terminal field or ordered deltas")
    for name in ("completion", "effective_model", "finish_reason", "reasoning"):
        if not _is_spec(paths[name]):
            raise StudyError(f"{where}.field_paths.{name} is malformed")
    tool_events = paths["tool_events"]
    if tool_events is not None:
        valid_tools = (_is_tool_event_rule(tool_events) if isinstance(tool_events, dict)
                       else isinstance(tool_events, list) and bool(tool_events)
                       and all(_is_tool_event_rule(rule) for rule in tool_events))
        if not valid_tools:
            raise StudyError(f"{where}.field_paths.tool_events is malformed")
    usage = paths["usage"]
    if not isinstance(usage, dict) or set(usage) != set(USAGE_KEYS) or not all(
            _is_spec(v) for v in usage.values()):
        raise StudyError(f"{where}.field_paths.usage must map {USAGE_KEYS} to specs or null")
    diag = config["diagnostic_map"]
    if not isinstance(diag, list):
        raise StudyError(f"{where}.diagnostic_map must be an array")
    for rule in diag:
        if not isinstance(rule, dict) or rule.get("code") not in DIAGNOSTIC_CODES:
            raise StudyError(f"{where}.diagnostic_map rule has an unknown code")
        if rule.get("source") == "stderr":
            if set(rule) != {"code", "source", "contains"} or not isinstance(rule["contains"], str):
                raise StudyError(f"{where}.diagnostic_map stderr rule is malformed")
        elif rule.get("source") == "event":
            ok = set(rule) in ({"code", "source", "match", "path", "contains"},
                               {"code", "source", "match", "path", "equals"})
            if not ok or not _is_spec(rule):
                raise StudyError(f"{where}.diagnostic_map event rule is malformed")
        else:
            raise StudyError(f"{where}.diagnostic_map rule source must be stderr or event")
    return Lane(family, config)


def verify_binary(lane: Lane) -> None:
    path = Path(lane.executable)
    if not path.is_file() or not os.access(path, os.X_OK):
        raise StudyError("pinned executable is missing or not executable", path=path)
    if sha256_bytes(path.read_bytes()) != lane.config["sha256"]:
        raise StudyError("pinned executable SHA-256 differs from the frozen value", path=path)


# ---------------------------------------------------------------------------
# Event field paths
# ---------------------------------------------------------------------------


def get_path(obj: Any, path: Sequence[Any]) -> Any:
    cur = obj
    for part in path:
        if isinstance(cur, dict) and isinstance(part, str) and part in cur:
            cur = cur[part]
        elif isinstance(cur, list) and isinstance(part, int) and -len(cur) <= part < len(cur):
            cur = cur[part]
        else:
            return _MISSING
    return cur


_MISSING = object()


def matching(events: Sequence[Any], spec: Mapping[str, Any]) -> list[Any]:
    out = []
    for event in events:
        if all(get_path(event, path) == value for path, value in spec.get("match", [])):
            out.append(event)
    return out


def values_at(events: Sequence[Any], spec: Mapping[str, Any] | None) -> list[Any]:
    if spec is None:
        return []
    return [v for e in matching(events, spec) for v in [get_path(e, spec["path"])] if v is not _MISSING]


def parse_events(stdout: bytes) -> tuple[list[Any], int]:
    import json

    events: list[Any] = []
    unparsed = 0
    for line in stdout.split(b"\n"):
        if not line.strip():
            continue
        try:
            events.append(json.loads(line.decode("utf-8")))
        except (UnicodeDecodeError, ValueError, RecursionError):
            unparsed += 1
    return events, unparsed


# ---------------------------------------------------------------------------
# Raw call result and extraction
# ---------------------------------------------------------------------------


@dataclass
class RawResult:
    started: bool
    exit_code: int | None = None
    signal: int | None = None
    elapsed_ms: int | None = None
    timed_out: bool = False
    deadline: bool = False
    aborted: bool = False
    auth_abort: bool = False
    runner_error: str | None = None
    stdin_error: str | None = None
    capture_error: str | None = None
    stdout: bytes = b""
    stderr: bytes = b""
    last_message: bytes | None = None
    sandbox_listing: list[str] = field(default_factory=list)
    #: Monotonic clock readings of this runner process: start, spawn and end.
    monotonic: dict[str, float | None] = field(default_factory=dict)
    #: Codex lane guards as evaluated in the scored environment.
    codex_probe: dict[str, Any] | None = None
    #: Antigravity startup silent-auth inspection result ("ok", "failed", or None).
    silent_auth: str | None = None
    #: Frozen command-line argument vector and environment variable names used for the call.
    argv: list[str] = field(default_factory=list)
    env_names: list[str] = field(default_factory=list)


@dataclass
class Extracted:
    final: bytes | None
    effective_models: list[str]
    completion: list[Any]
    usage: dict[str, Any]
    finish_reason: str | None
    tool_attempts: int
    tool_successes: int
    reasoning_blocks: int
    diagnostics: list[str]
    unparsed_lines: int
    #: The event or stderr line behind each diagnostic code (Section 12: persist the source event).
    diagnostic_evidence: list[dict[str, Any]] = field(default_factory=list)
    #: Values at the trusted served-model path that are neither a string nor JSON null.
    nonstring_models: list[Any] = field(default_factory=list)


def extract(lane: Lane, raw: RawResult) -> Extracted:
    paths = lane.config["field_paths"]
    events, unparsed = parse_events(raw.stdout)
    final_spec = paths["final"]
    if final_spec["mode"] == "last_message_file":
        final = raw.last_message
    else:
        values = [v for v in values_at(events, final_spec) if isinstance(v, str)]
        if not values:
            final = None
        elif final_spec["mode"] == "terminal":
            final = values[-1].encode("utf-8", "surrogatepass")
        else:
            final = "".join(values).encode("utf-8", "surrogatepass")
    served = values_at(events, paths["effective_model"])
    models = [v for v in served if isinstance(v, str)]
    # JSON null reports no identifier, as nullable fields do throughout Section 12.
    nonstring = [v for v in served if v is not None and not isinstance(v, str)]
    usage: dict[str, Any] = {}
    for name in USAGE_KEYS:
        found = values_at(events, paths["usage"][name])
        if name == "native":
            usage[name] = found[-1] if found else None
        else:
            ints = [v for v in found if isinstance(v, int) and not isinstance(v, bool)]
            usage[name] = ints[-1] if ints else None
    finish = [v for v in values_at(events, paths["finish_reason"]) if isinstance(v, str)]
    tool_rules = _tool_event_rules(paths["tool_events"])
    attempts = successes = 0
    if tool_rules:
        for event in events:
            matched_rules = [rule for rule in tool_rules if matching([event], rule)]
            if not matched_rules:
                continue
            attempts += 1
            if any(get_path(event, rule["success"]["path"]) == rule["success"]["equals"]
                   for rule in matched_rules):
                successes += 1
    reasoning = values_at(events, paths["reasoning"])
    diagnostics: list[str] = []
    evidence: list[dict[str, Any]] = []
    stderr_text = raw.stderr.decode("utf-8", "replace")

    def stderr_line(marker: str) -> str:
        return next((line for line in stderr_text.splitlines() if marker in line), marker)

    for number, rule in enumerate(lane.config["diagnostic_map"]):
        if rule["source"] == "stderr":
            if rule["contains"] in stderr_text:
                diagnostics.append(rule["code"])
                evidence.append({"code": rule["code"], "source": "stderr", "rule": number,
                                 "line": stderr_line(rule["contains"])})
        else:
            for index, event in enumerate(events):
                if event not in matching([event], rule):
                    continue
                value = get_path(event, rule["path"])
                if value is _MISSING:
                    continue
                if ("equals" in rule and value == rule["equals"]) or (
                        "contains" in rule and isinstance(value, str) and rule["contains"] in value):
                    diagnostics.append(rule["code"])
                    evidence.append({"code": rule["code"], "source": "event", "rule": number,
                                     "event_index": index, "event": event})
    if lane.family == "google":
        marks = adapter("antigravity").STDERR_AUTH_FAIL_MARKS
        found = [mark for mark in marks if mark in stderr_text]
        if raw.auth_abort or found:
            diagnostics.append("auth_failure")
            evidence.append({"code": "auth_failure", "source": "stderr" if found else "silent_auth",
                             "rule": "STDERR_AUTH_FAIL_MARKS",
                             "line": stderr_line(found[0]) if found else "silent-auth inspection failed"})
    return Extracted(final, models, values_at(events, paths["completion"]), usage,
                     finish[-1] if finish else None, attempts, successes, len(reasoning),
                     diagnostics, unparsed, evidence, nonstring)


# ---------------------------------------------------------------------------
# Classification (Section 12 table; first matching row)
# ---------------------------------------------------------------------------

CLASS_OF = {
    "leakage": "integrity_breach", "tool_succeeded": "integrity_breach",
    "pin_mismatch": "integrity_breach", "packet_mismatch": "integrity_breach",
    "integrity_failure": "integrity_breach", "aborted_after_invalid": "administrative",
    "auth_failure": "infrastructure", "quota_exhausted": "infrastructure",
    "provider_outage": "infrastructure", "runner_error": "infrastructure",
    "capture_error": "infrastructure", "interrupted": "infrastructure", "deadline": "infrastructure",
    "isolated_timeout": "itt", "clustered_timeout": "uncertain", "model_refusal": "itt",
    "execution_unknown": "uncertain", "empty_final": "itt", "oversize_output": "itt",
    "schema_invalid": "itt", "valid": "observed",
}


@dataclass
class Observation:
    integrity: list[str] = field(default_factory=list)
    aborted: bool = False
    diagnostics: list[str] = field(default_factory=list)
    runner_error: bool = False
    stdin_error: bool = False
    capture_error: bool = False
    interrupted: bool = False
    deadline: bool = False
    timed_out: bool = False
    exit_code: int | None = None
    signal: int | None = None
    terminal_error: bool = False
    validation: Validation | None = None


def classify(obs: Observation) -> tuple[str, str]:
    for code in INTEGRITY_CODES:
        if code in obs.integrity:
            return code, CLASS_OF[code]
    if obs.aborted:
        return "aborted_after_invalid", "administrative"
    for code in ("auth_failure", "quota_exhausted", "provider_outage"):
        if code in obs.diagnostics:
            return code, "infrastructure"
    if obs.runner_error:
        return "runner_error", "infrastructure"
    if obs.capture_error:
        return "capture_error", "infrastructure"
    if obs.interrupted:
        return "interrupted", "infrastructure"
    if obs.deadline:
        return "deadline", "infrastructure"
    if obs.timed_out:
        return "isolated_timeout", "itt"
    if "model_refusal" in obs.diagnostics:
        return "model_refusal", "itt"
    if obs.exit_code != 0 or obs.signal is not None or obs.terminal_error:
        return "execution_unknown", "uncertain"
    # Early termination can itself break the pipe. Only an otherwise normal
    # completion makes incomplete input a runner failure, even with a final.
    if obs.stdin_error:
        return "runner_error", "infrastructure"
    if obs.validation is None:
        return "execution_unknown", "uncertain"
    if obs.validation.status in ("empty_final", "oversize_output", "schema_invalid"):
        return obs.validation.status, "itt"
    return "valid", "observed"


def pin_matches(model: str, pin: str) -> bool:
    """Section 3: "Compare every model identifier reported in a trusted served-model field
    with the requested pin as decoded strings encoded in UTF-8. Require byte-for-byte
    equality." A case variant, alias, prefix or suffixed version is a contradiction. A
    decoded string that cannot be encoded in UTF-8 (a lone surrogate) is not the pin."""
    try:
        return model.encode("utf-8") == pin.encode("utf-8")
    except UnicodeEncodeError:
        return False


def observe(lane: Lane, raw: RawResult, extracted: Extracted | None,
            validation: Validation | None, *, integrity: Sequence[str] = ()) -> Observation:
    obs = Observation(integrity=list(integrity), aborted=raw.aborted,
                      runner_error=raw.runner_error is not None,
                      stdin_error=raw.stdin_error is not None,
                      capture_error=raw.capture_error is not None, deadline=raw.deadline,
                      timed_out=raw.timed_out, exit_code=raw.exit_code, signal=raw.signal,
                      validation=validation)
    if extracted is not None:
        obs.diagnostics = list(extracted.diagnostics)
        if extracted.tool_successes:
            obs.integrity.append("tool_succeeded")
        if extracted.nonstring_models or any(
                not pin_matches(model, PINS[lane.family]) for model in extracted.effective_models):
            obs.integrity.append("pin_mismatch")
        completion = lane.config["field_paths"]["completion"]
        if completion is not None and extracted.completion:
            ok = completion.get("success_values", [])
            obs.terminal_error = any(value not in ok for value in extracted.completion)
    return obs


# ---------------------------------------------------------------------------
# Sandbox, environment and argument vectors
# ---------------------------------------------------------------------------


def _ancestors_clean(path: Path) -> bool:
    return not any((parent / marker).exists() for parent in [path, *path.resolve().parents]
                   for marker in PROJECT_MARKERS)


@dataclass
class Sandbox:
    root: Path
    work: Path
    tmp: Path
    home: Path

    def listing(self) -> list[str]:
        out = []
        for base, dirs, files in os.walk(self.root, followlinks=False):
            for name in files:
                out.append(os.path.relpath(os.path.join(base, name), self.root))
        return sorted(out)

    def remove(self) -> None:
        shutil.rmtree(self.root, ignore_errors=True)


def make_sandbox(lane: Lane, call_id: str) -> Sandbox:
    parent = Path(lane.config["sandbox_parent"])
    parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    root = Path(tempfile.mkdtemp(prefix=f"crs-{call_id}-", dir=parent))
    os.chmod(root, 0o700)
    if not _ancestors_clean(root):
        shutil.rmtree(root, ignore_errors=True)
        raise StudyError("sandbox has a repository or instruction-file ancestor", path=root)
    work = root / "work"
    tmp = root / "tmp"
    work.mkdir(mode=0o700)
    tmp.mkdir(mode=0o700)
    if lane.family == "google":
        home = Path(adapter("antigravity").isolated_home(str(root), lane.config["real_home"]))
    else:
        home = root / "home"
        home.mkdir(mode=0o700)
        for rel in lane.config["credential_links"]:
            source = Path(lane.config["real_home"], rel)
            if not source.exists():
                raise StudyError("credential-store link source is missing", path=source)
            target = home / rel
            target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            os.symlink(source, target)
    return Sandbox(root, work, tmp, Path(home))


def lane_env(lane: Lane, sandbox: Sandbox) -> dict[str, str]:
    """Constructed from empty: frozen allowlisted values, private temp, clean home."""
    env = {k: v for k, v in lane.config["env"].items() if k in ENV_ALLOWLIST}
    env["HOME"] = str(sandbox.home)
    env["TMPDIR"] = str(sandbox.tmp)
    if lane.family == "google":
        env = adapter("antigravity").agy_env(env, home=str(sandbox.home))
    return env


def claude_argv(exe: str) -> list[str]:
    return [exe, "-p", "--safe-mode", "--restricted", "--strict-mcp-config", "--tools", "",
            "--permission-mode", "dontAsk", "--no-session-persistence", "--model", PINS["anthropic"],
            "--effort", "high", "--output-format", "stream-json", "--verbose"]


def codex_argv(exe: str, lane_args: Sequence[str], workdir: str, last_file: str) -> list[str]:
    return [exe, "exec", "--ignore-user-config", "--ephemeral", "--json", "--disable", "hooks",
            "--disable", "plugins", "-m", PINS["openai"], "-c", "model_reasoning_effort=high",
            "-c", "project_doc_max_bytes=0", *lane_args, "--skip-git-repo-check", "-C", workdir,
            "--output-last-message", last_file, "-"]


def gemini_argv(exe: str, message: str, effort_flag: bool) -> list[str]:
    argv = [exe, "-p", message, "--mode", "plan", "--sandbox", "--output-format", "stream-json",
            "--model", PINS["google"]]
    if effort_flag:
        argv += ["--effort", "high"]
    return argv


_CODEX_PROBE = r"""
import importlib.util, json, subprocess, sys
path, exe, workdir = sys.argv[1:4]
extra = json.loads(sys.argv[4]) if len(sys.argv) > 4 else []
spec = importlib.util.spec_from_file_location("crs_probe_codex", path)
module = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = module
spec.loader.exec_module(module)
out = {"conflict": module.admin_config_conflict(), "verified": None, "args": None,
       "overrides": None, "mcp_disabled": None, "mcp_verified": False,
       "auth_status": None, "error": None}
if out["conflict"] is None:
    out["verified"] = bool(module.confinement_verified(exe))
    if out["verified"]:
        try:
            overrides = module.lane_config_overrides(exe, extra_config=extra)
            disables = module.mcp_disable_overrides(exe, overrides, workdir)
            all_overrides = overrides + disables
            out["overrides"] = all_overrides
            out["mcp_disabled"] = disables
            out["mcp_verified"] = True
            args = []
            for override in all_overrides:
                args.extend(["-c", override])
            out["args"] = args
        except Exception as exc:
            out["error"] = f"{type(exc).__name__}: {exc}"
    try:
        login = subprocess.run([exe, "login", "status"], cwd=workdir, capture_output=True,
                               text=True, stdin=subprocess.DEVNULL, timeout=5)
        if login.returncode == 0:
            text = (login.stdout or login.stderr or "").strip()
            out["auth_status"] = text or None
    except Exception:
        pass
sys.stdout.write(json.dumps(out))
"""


def codex_lane_args(exe: str, workdir: str, *, env: Mapping[str, str] | None = None,
                    extra_config: Sequence[str] = (),
                    timeout: float = CALL_TIMEOUT_SECONDS) -> tuple[list[str], dict[str, Any]]:
    """Section 12: ``admin_config_conflict()`` refusal, ``confinement_verified(cli)`` and the
    pinned ``lane_config_overrides(cli, extra_config=...)`` + ``mcp_disable_overrides`` logic,
    in the environment of the scored call.

    The administrator check first runs here, in the runner's own environment (machine
    configuration). The pinned adapter code then runs in a child Python process given
    exactly the scored call's environment (constructed from empty, the per-call clean
    HOME and private TMPDIR), so ``codex sandbox``, ``codex mcp list`` and
    ``codex login status`` read the same configuration as the scored process, inherit no
    provider keys or proxy settings, and leave their probe files in the per-call home.
    """
    codex = adapter("codex")
    conflict = codex.admin_config_conflict()
    if conflict:
        raise StudyError(f"administrator Codex configuration present: {conflict}")
    if env is None:
        raise StudyError("Codex lane guards need the scored call's environment")
    combined_extra = [*extra_config, *CODEX_STUDY_OVERRIDES]
    proc = subprocess.Popen([sys.executable, "-I", "-c", _CODEX_PROBE, str(ADAPTER_FILES["codex"]),
                             exe, workdir, json.dumps(combined_extra)], cwd=workdir, env=dict(env),
                            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            start_new_session=True)
    try:
        out, err = proc.communicate(timeout=max(1.0, timeout))
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            pass
        proc.communicate()
        raise StudyError("Codex lane guard probes exceeded the call limit")
    if proc.returncode != 0:
        raise StudyError(f"Codex lane guard probes failed: {err.decode('utf-8', 'replace')[-300:]}")
    try:
        result = json.loads(out.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise StudyError(f"Codex lane guard probes returned no result: {exc}") from exc
    probe = {"env_names": sorted(env), "conflict": result.get("conflict"),
             "verified": result.get("verified"), "error": result.get("error"),
             "overrides": result.get("overrides"), "mcp_disabled": result.get("mcp_disabled"),
             "mcp_verified": bool(result.get("mcp_verified")),
             "auth_status": result.get("auth_status"), "args": result.get("args")}
    if result.get("conflict"):
        raise StudyError(f"administrator Codex configuration present: {result['conflict']}")
    if not result.get("verified"):
        raise StudyError("Codex confinement probe failed")
    if result.get("error"):
        raise StudyError(f"Codex lane configuration failed: {result['error']}")
    args = result.get("args")
    if not isinstance(args, list) or not all(isinstance(a, str) for a in args):
        raise StudyError("Codex lane configuration returned no argument list")
    if "--sandbox" in args:
        raise StudyError("legacy broad-read sandbox is ineligible")
    return args, probe


# ---------------------------------------------------------------------------
# Process execution
# ---------------------------------------------------------------------------


@dataclass
class CallControl:
    """Shared stop signals for a wave: abort (integrity) and the absolute deadline."""
    abort: threading.Event = field(default_factory=threading.Event)
    deadline_utc: Any = None


def _kill_group(proc: subprocess.Popen, clock: Clock) -> None:
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except OSError:
        pass
    end = clock.monotonic() + CLEANUP_SECONDS
    while clock.monotonic() < end:
        if proc.poll() is not None:
            break
        clock.sleep(0.05)
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except OSError:
        pass
    try:
        proc.wait(timeout=CLEANUP_SECONDS)
    except subprocess.TimeoutExpired:
        pass


def _preserve_sandbox(sandbox: Sandbox, target: Path) -> list[str]:
    """Copy what the CLI left in its per-call home, work and temp directories.

    Section 11: "Preserve the CLI's exposed reasoning artifacts locally". The copy
    keeps regular files and records symbolic links (the credential-store link is
    recorded, never followed). Other special files are listed and skipped.
    """
    skipped = []
    for base, dirs, files in os.walk(sandbox.root, followlinks=False):
        rel_base = os.path.relpath(base, sandbox.root)
        os.makedirs(target / rel_base, mode=0o700, exist_ok=True)
        for name in list(dirs) + files:
            source = os.path.join(base, name)
            dest = target / rel_base / name
            if os.path.islink(source):
                (target / rel_base / (name + ".symlink")).write_text(os.readlink(source), encoding="utf-8")
                if name in dirs:
                    dirs.remove(name)
            elif name in files:
                if os.path.isfile(source):
                    shutil.copyfile(source, dest)
                    os.chmod(dest, 0o600)
                else:
                    skipped.append(os.path.relpath(source, sandbox.root))
    return skipped


def read_streams(raw: RawResult, call_dir: Path, family: str) -> None:
    """Keep independent evidence even if one captured stream is unreadable."""
    def read(name: str) -> bytes | None:
        try:
            return (call_dir / name).read_bytes()
        except FileNotFoundError:
            return None
        except OSError as exc:
            raw.capture_error = raw.capture_error or f"{name}: {exc}"
            return None

    raw.stdout = read("stdout.bin") or b""
    raw.stderr = read("stderr.bin") or b""
    if family == "openai":
        raw.last_message = read("last-message.txt")


def run_process(lane: Lane, message: str, call_dir: Path, call_id: str, *, clock: Clock,
                control: CallControl, on_spawn: Callable[[int], None] | None = None,
                timeout_seconds: float = CALL_TIMEOUT_SECONDS) -> RawResult:
    """Start the pinned executable directly, enforce the monotonic limit, capture bytes.

    Every failure of the runner itself before or while the process runs (sandbox,
    probes, auth lock, spawn, bookkeeping) is a ``runner_error``; a started process
    group is terminated before the receipt is written. A stop that arrives before
    spawning (integrity abort, absolute deadline) starts no process.
    """
    started_mono = clock.monotonic()
    raw = RawResult(started=False)
    raw.monotonic = {"start": started_mono, "spawned": None, "ended": None}
    sandbox: Sandbox | None = None
    proc: subprocess.Popen | None = None
    stdout_path = call_dir / "stdout.bin"
    stderr_path = call_dir / "stderr.bin"
    lock_fd = None
    agy = adapter("antigravity") if lane.family == "google" else None
    try:
        sandbox = make_sandbox(lane, call_id)
        (call_dir / "spawn.json").write_text(_json({"sandbox": str(sandbox.root)}), encoding="utf-8")
        env = lane_env(lane, sandbox)
        stdin_bytes: bytes | None = message.encode("utf-8")
        if lane.family == "anthropic":
            argv = claude_argv(lane.executable)
        elif lane.family == "openai":
            lane_args, raw.codex_probe = codex_lane_args(
                lane.executable, str(sandbox.work), env=env,
                extra_config=lane.config.get("extra_config", ()),
                timeout=timeout_seconds - (clock.monotonic() - started_mono))
            (call_dir / "codex-probe.json").write_text(_json(raw.codex_probe), encoding="utf-8")
            argv = codex_argv(lane.executable, lane_args, str(sandbox.work), str(call_dir / "last-message.txt"))
        else:
            argv = gemini_argv(lane.executable, message, lane.config["effort_flag"])
            stdin_bytes = None
        raw.argv = list(argv)
        raw.env_names = sorted(env)
        (call_dir / "argv.json").write_text(_json(argv), encoding="utf-8")
        (call_dir / "env-names.json").write_text(_json(raw.env_names), encoding="utf-8")
        prior_offsets = {}
        if agy is not None:
            lock_fd, _ = agy._open_auth_lock(timeout_seconds)
            prior_offsets = agy._cli_log_offsets(str(sandbox.home))
        if control.abort.is_set():
            raw.aborted = True
            return raw
        if control.deadline_utc is not None and clock.now() >= control.deadline_utc:
            raw.deadline = True
            return raw
        with open(stdout_path, "wb") as out_fh, open(stderr_path, "wb") as err_fh:
            proc = subprocess.Popen(
                argv, cwd=str(sandbox.work), env=env,
                stdin=subprocess.PIPE if stdin_bytes is not None else subprocess.DEVNULL,
                stdout=out_fh, stderr=err_fh, start_new_session=True, close_fds=True)
        raw.started = True
        raw.monotonic["spawned"] = clock.monotonic()
        if on_spawn is not None:
            on_spawn(proc.pid)
        writer = None
        if stdin_bytes is not None:
            stdin_error = "stdin delivery did not complete"

            def feed() -> None:
                nonlocal stdin_error
                try:
                    try:
                        if proc.stdin.write(stdin_bytes) != len(stdin_bytes):
                            raise OSError("short write")
                    finally:
                        proc.stdin.close()
                except OSError as exc:
                    stdin_error = f"stdin delivery failed: {exc}"
                else:
                    stdin_error = None

            writer = threading.Thread(target=feed, daemon=True)
            writer.start()
        auth_state = None
        spawned_mono = clock.monotonic()
        while True:
            if proc.poll() is not None:
                if agy is not None and auth_state is None:
                    # A fast exit can leave the only auth diagnostic in the CLI log.
                    tail = stderr_path.read_bytes()[-65536:].decode("utf-8", "replace")
                    auth_state = agy._inspect_startup_auth(str(sandbox.home), prior_offsets, tail)
                    raw.auth_abort = auth_state == "failed"
                if agy is not None:
                    raw.silent_auth = auth_state
                break
            if agy is not None and lock_fd is not None and auth_state is None:
                tail = stderr_path.read_bytes()[-65536:].decode("utf-8", "replace")
                auth_state = agy._inspect_startup_auth(str(sandbox.home), prior_offsets, tail)
                if auth_state is not None:
                    raw.silent_auth = auth_state
                if auth_state is not None or (
                        clock.monotonic() - spawned_mono >= agy.AUTH_LOCK_TIMEOUT_S):
                    fd, lock_fd = lock_fd, None
                    agy._release_auth_lock(fd)
                if auth_state == "failed":
                    raw.auth_abort = True
                    _kill_group(proc, clock)
                    break
            if agy is not None:
                text = stderr_path.read_bytes().decode("utf-8", "replace")
                if any(mark in text for mark in agy.STDERR_AUTH_FAIL_MARKS):
                    raw.auth_abort = True
                    _kill_group(proc, clock)
                    break
            if control.abort.is_set():
                raw.aborted = True
                _kill_group(proc, clock)
                break
            if control.deadline_utc is not None and clock.now() >= control.deadline_utc:
                raw.deadline = True
                _kill_group(proc, clock)
                break
            if clock.monotonic() - started_mono >= timeout_seconds:
                raw.timed_out = True
                _kill_group(proc, clock)
                break
            clock.sleep(0.05)
        if writer is not None:
            writer.join(timeout=CLEANUP_SECONDS)
            raw.stdin_error = stdin_error
        code = proc.returncode
        if code is not None and code < 0:
            raw.signal = -code
        else:
            raw.exit_code = code
    except Exception as exc:  # noqa: BLE001 - Section 12: a runner failure is runner_error
        raw.runner_error = f"{type(exc).__name__}: {exc}"
        if proc is not None and proc.poll() is None:
            _kill_group(proc, clock)
    finally:
        if proc is not None:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                pass
        if agy is not None and lock_fd is not None:
            agy._release_auth_lock(lock_fd)
        raw.monotonic["ended"] = clock.monotonic()
        raw.elapsed_ms = int((raw.monotonic["ended"] - started_mono) * 1000)
        read_streams(raw, call_dir, lane.family)
        if sandbox is not None:
            try:
                raw.sandbox_listing = sandbox.listing()
                skipped = _preserve_sandbox(sandbox, call_dir / "sandbox")
                if skipped:
                    raw.sandbox_listing += [f"skipped:{name}" for name in skipped]
            except OSError as exc:
                raw.capture_error = raw.capture_error or f"sandbox preservation failed: {exc}"
            sandbox.remove()
    return raw


def _json(value: Any) -> str:
    from scripts.eval.cross_review_study.core import J

    return J(value) + "\n"


def _ps(*args: str) -> str:
    try:
        proc = subprocess.run(["ps", *args], capture_output=True, text=True, timeout=CLEANUP_SECONDS,
                              env={"PATH": "/bin:/usr/bin", "LC_ALL": "C"})
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise StudyError(f"cannot confirm process state with ps: {exc}") from exc
    if proc.returncode or not proc.stdout.strip():
        raise StudyError(f"cannot confirm process state with ps (exit {proc.returncode})")
    return proc.stdout


def process_start_time(pid: int) -> str:
    """Require a start time for a newly spawned or observed live leader."""
    return _ps("-o", "lstart=", "-p", str(pid)).strip()


def group_members(pgid: int) -> list[int]:
    """Live (non-zombie) processes whose process group is ``pgid``."""
    members = []
    for line in _ps("-A", "-o", "pid=,pgid=,stat=").splitlines():
        parts = line.split()
        if len(parts) != 3 or not parts[0].isdigit() or not parts[1].isdigit():
            raise StudyError("cannot confirm process state from malformed ps output")
        if parts[1] == str(pgid) and not parts[2].startswith("Z"):
            members.append(int(parts[0]))
    return members


def spawn_record(pid: int, executable: str) -> dict[str, Any]:
    """What ``recover_interrupted`` needs to confirm an owned group: its ID and the
    leader's start time (a reused ID has a different leader start time)."""
    return {"pid": pid, "pgid": pid, "executable": executable, "leader_start": process_start_time(pid)}


def owned_group_alive(info: Mapping[str, Any]) -> bool:
    """Whether the owned process group recorded in ``info`` still has a live member.

    The group was created by ``start_new_session``; its ID cannot be reused while
    any member lives. If the leader is present, its start time must match the
    recorded one (otherwise the ID now names another group and ours has exited).
    A leader that exited while children remain leaves the group alive.
    """
    pgid = int(info["pgid"])
    members = group_members(pgid)
    if not members:
        return False
    if not info.get("leader_start"):
        raise StudyError(f"cannot confirm ownership of group {pgid} without leader start time")
    if pgid in members and process_start_time(pgid) != info["leader_start"]:
        return False
    return True


def process_alive(pgid: int, executable: str | None = None) -> bool:
    """Compatibility wrapper: any live member of the group counts."""
    return bool(group_members(pgid))


def terminate_group(pgid: int) -> None:
    """SIGTERM the owned group, allow the cleanup period, then SIGKILL what remains."""
    import time

    try:
        os.killpg(pgid, signal.SIGTERM)
    except OSError:
        return
    end = time.monotonic() + CLEANUP_SECONDS
    while time.monotonic() < end and group_members(pgid):
        time.sleep(0.05)
    try:
        os.killpg(pgid, signal.SIGKILL)
    except OSError:
        return
    for _ in range(100):
        if not group_members(pgid):
            return
        time.sleep(0.05)
