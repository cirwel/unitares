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
import os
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


def validate_lane(family: str, config: Any) -> Lane:
    """Refuse an incomplete or malformed frozen lane configuration."""
    where = f"lanes.{family}"
    if family not in FAMILIES:
        raise StudyError(f"{where}: unknown family")
    if not isinstance(config, dict) or set(config) != LANE_KEYS:
        raise StudyError(f"{where}: fields must be exactly {sorted(LANE_KEYS)}")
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
    if paths["tool_events"] is not None and not (
            _is_spec(paths["tool_events"], needs_path=False)
            and isinstance(paths["tool_events"].get("success"), dict)):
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
        except (UnicodeDecodeError, ValueError):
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
    capture_error: str | None = None
    stdout: bytes = b""
    stderr: bytes = b""
    last_message: bytes | None = None
    sandbox_listing: list[str] = field(default_factory=list)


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
            final = values[-1].encode("utf-8")
        else:
            final = "".join(values).encode("utf-8")
    models = [v for v in values_at(events, paths["effective_model"]) if isinstance(v, str)]
    usage: dict[str, Any] = {}
    for name in USAGE_KEYS:
        found = values_at(events, paths["usage"][name])
        if name == "native":
            usage[name] = found[-1] if found else None
        else:
            ints = [v for v in found if isinstance(v, int) and not isinstance(v, bool)]
            usage[name] = ints[-1] if ints else None
    finish = [v for v in values_at(events, paths["finish_reason"]) if isinstance(v, str)]
    tools = paths["tool_events"]
    attempts = successes = 0
    if tools is not None:
        for event in matching(events, tools):
            attempts += 1
            success = tools["success"]
            if get_path(event, success["path"]) == success["equals"]:
                successes += 1
    reasoning = values_at(events, paths["reasoning"])
    diagnostics: list[str] = []
    stderr_text = raw.stderr.decode("utf-8", "replace")
    for rule in lane.config["diagnostic_map"]:
        if rule["source"] == "stderr":
            if rule["contains"] in stderr_text:
                diagnostics.append(rule["code"])
        else:
            for value in values_at(events, rule):
                if "equals" in rule and value == rule["equals"]:
                    diagnostics.append(rule["code"])
                elif "contains" in rule and isinstance(value, str) and rule["contains"] in value:
                    diagnostics.append(rule["code"])
    if lane.family == "google":
        marks = adapter("antigravity").STDERR_AUTH_FAIL_MARKS
        if raw.auth_abort or any(mark in stderr_text for mark in marks):
            diagnostics.append("auth_failure")
    return Extracted(final, models, values_at(events, paths["completion"]), usage,
                     finish[-1] if finish else None, attempts, successes, len(reasoning),
                     diagnostics, unparsed)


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
    if obs.validation is None:
        return "execution_unknown", "uncertain"
    if obs.validation.status in ("empty_final", "oversize_output", "schema_invalid"):
        return obs.validation.status, "itt"
    return "valid", "observed"


def observe(lane: Lane, raw: RawResult, extracted: Extracted | None,
            validation: Validation | None, *, integrity: Sequence[str] = ()) -> Observation:
    obs = Observation(integrity=list(integrity), aborted=raw.aborted,
                      runner_error=raw.runner_error is not None,
                      capture_error=raw.capture_error is not None, deadline=raw.deadline,
                      timed_out=raw.timed_out, exit_code=raw.exit_code, signal=raw.signal,
                      validation=validation)
    if extracted is not None:
        obs.diagnostics = list(extracted.diagnostics)
        if extracted.tool_successes:
            obs.integrity.append("tool_succeeded")
        pin = PINS[lane.family]
        if any(model != pin for model in extracted.effective_models):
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


def codex_lane_args(exe: str, workdir: str) -> list[str]:
    codex = adapter("codex")
    conflict = codex.admin_config_conflict()
    if conflict:
        raise StudyError(f"administrator Codex configuration present: {conflict}")
    if not codex.confinement_verified(exe):
        raise StudyError("Codex confinement probe failed")
    args = codex.lane_config_args(exe, workdir)
    if "--sandbox" in args:
        raise StudyError("legacy broad-read sandbox is ineligible")
    return args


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


def run_process(lane: Lane, message: str, call_dir: Path, call_id: str, *, clock: Clock,
                control: CallControl, on_spawn: Callable[[int], None] | None = None,
                timeout_seconds: float = CALL_TIMEOUT_SECONDS) -> RawResult:
    """Start the pinned executable directly, enforce the monotonic limit, capture bytes."""
    started_mono = clock.monotonic()
    raw = RawResult(started=False)
    sandbox: Sandbox | None = None
    stdout_path = call_dir / "stdout.bin"
    stderr_path = call_dir / "stderr.bin"
    last_path = call_dir / "last-message.txt"
    lock_fd = None
    agy = adapter("antigravity") if lane.family == "google" else None
    try:
        sandbox = make_sandbox(lane, call_id)
        env = lane_env(lane, sandbox)
        stdin_bytes: bytes | None = message.encode("utf-8")
        if lane.family == "anthropic":
            argv = claude_argv(lane.executable)
        elif lane.family == "openai":
            argv = codex_argv(lane.executable, codex_lane_args(lane.executable, str(sandbox.work)),
                              str(sandbox.work), str(last_path))
        else:
            argv = gemini_argv(lane.executable, message, lane.config["effort_flag"])
            stdin_bytes = None
        (call_dir / "argv.json").write_text(_json(argv), encoding="utf-8")
        (call_dir / "env-names.json").write_text(_json(sorted(env)), encoding="utf-8")
        prior_offsets = {}
        if agy is not None:
            lock_fd, _ = agy._open_auth_lock(timeout_seconds)
            prior_offsets = agy._cli_log_offsets(str(sandbox.home))
        with open(stdout_path, "wb") as out_fh, open(stderr_path, "wb") as err_fh:
            proc = subprocess.Popen(
                argv, cwd=str(sandbox.work), env=env,
                stdin=subprocess.PIPE if stdin_bytes is not None else subprocess.DEVNULL,
                stdout=out_fh, stderr=err_fh, start_new_session=True, close_fds=True)
        raw.started = True
        if on_spawn is not None:
            on_spawn(proc.pid)
        writer = None
        if stdin_bytes is not None:
            def feed() -> None:
                try:
                    proc.stdin.write(stdin_bytes)
                except OSError:
                    pass
                finally:
                    try:
                        proc.stdin.close()
                    except OSError:
                        pass
            writer = threading.Thread(target=feed, daemon=True)
            writer.start()
        auth_state = None
        spawned_mono = clock.monotonic()
        while True:
            if proc.poll() is not None:
                break
            if agy is not None and lock_fd is not None and auth_state is None:
                tail = stderr_path.read_bytes()[-65536:].decode("utf-8", "replace")
                auth_state = agy._inspect_startup_auth(str(sandbox.home), prior_offsets, tail)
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
        code = proc.returncode
        if code is not None and code < 0:
            raw.signal = -code
        else:
            raw.exit_code = code
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            pass
    except StudyError as exc:
        raw.runner_error = str(exc)
    except OSError as exc:
        raw.runner_error = f"{type(exc).__name__}: {exc}"
    finally:
        if agy is not None and lock_fd is not None:
            agy._release_auth_lock(lock_fd)
        raw.elapsed_ms = int((clock.monotonic() - started_mono) * 1000)
        try:
            raw.stdout = stdout_path.read_bytes() if stdout_path.exists() else b""
            raw.stderr = stderr_path.read_bytes() if stderr_path.exists() else b""
            if lane.family == "openai":
                raw.last_message = last_path.read_bytes() if last_path.exists() else None
        except OSError as exc:
            raw.capture_error = str(exc)
        if sandbox is not None:
            raw.sandbox_listing = sandbox.listing()
            sandbox.remove()
    return raw


def _json(value: Any) -> str:
    from scripts.eval.cross_review_study.core import J

    return J(value) + "\n"


def process_alive(pgid: int, executable: str) -> bool:
    """Whether the owned process group still runs the recorded executable."""
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return False
    proc = subprocess.run(["ps", "-o", "command=", "-p", str(pgid)], capture_output=True, text=True,
                          check=False)
    return proc.stdout.strip().startswith(executable)


def terminate_group(pgid: int) -> None:
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(pgid, sig)
        except OSError:
            return
