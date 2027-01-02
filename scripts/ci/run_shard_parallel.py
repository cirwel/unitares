#!/usr/bin/env python3
"""Run a CI pytest shard across parallel worker subprocesses on one runner.

Preserves the exact file partition produced by `.github/workflows/tests.yml`,
keeps live PostgreSQL tests serialized through `tests/test_db_utils.py`'s
cross-process flock (`/tmp/unitares-test-db-governance_test.lock`), isolates
per-worker pytest caches and sentinel logs, combines per-worker coverage into
`COVERAGE_FILE`, and merges per-file timings into `--shard-timings`.
"""

from __future__ import annotations

import argparse
import json
import os
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import tomllib
from pathlib import Path
from typing import Mapping, Sequence


DEFAULT_MAX_WORKERS = 4
DEFAULT_FILE_WEIGHT = 1.5
INTERRUPT_GRACE_SECONDS = 5.0

# Advisory per-file seconds from hosted CI shard-timing artifacts. Most
# weights are from Python 3.14 in run 52641973889. The first two are medians
# across both interpreters in runs 53083646259 and 53085335003.
# Used only to balance worker assignment via LPT packing;
# every resolved test file runs regardless of whether it appears here.
DEFAULT_FILE_WEIGHTS: dict[str, float] = {
    "tests/test_eisv_s_validation_v1.py": 264.0,
    "tests/test_pr_babysitter_queue.py": 186.6,
    "tests/test_unitares_cli_script.py": 79.4,
    "tests/test_review_gate.py": 63.5,
    "tests/test_tool_edge_index.py": 40.8,
    "tests/test_plist_env_overlay.py": 32.9,
    "tests/test_local_install.py": 29.6,
    "tests/test_adopt_lane_client.py": 29.1,
    "tests/test_hint_target_advertisement.py": 28.8,
    "tests/test_ingest_review_records.py": 23.3,
    "tests/test_ingest_ci_findings.py": 22.6,
    "tests/test_flag_catalog_extraction.py": 20.0,
    "tests/test_ci_test_gate.py": 19.7,
    "tests/test_macos_scope.py": 19.7,
    "tests/test_mcp_unknown_parameters.py": 18.9,
    "tests/test_kg_canary_runtime.py": 15.7,
    "tests/test_check_plugin_attestation_rule.py": 15.6,
    "tests/test_eisv_s_setpoint.py": 15.6,
    "tests/test_outcome_provenance_filter.py": 12.9,
    "tests/test_analysis_tools.py": 12.7,
    "tests/test_postgres_backend_integration.py": 12.3,
    "tests/test_skill_freshness_check.py": 12.0,
    "tests/test_calibration_module.py": 12.0,
    "tests/test_generate_tool_docs.py": 10.8,
    "tests/test_direct_runner.py": 10.6,
    "tests/test_dialectic_live_build_assets.py": 10.5,
    "tests/test_backup_compose_script.py": 10.5,
    "tests/test_runtime_ast_invariants.py": 10.3,
}

_SKIP_DIR_NAMES = {"__pycache__", ".git"}


def is_test_file(path: Path) -> bool:
    """Match pyproject.toml `python_files = ["test_*.py", "*_test.py"]`."""
    return path.is_file() and (
        path.name.startswith("test_") or path.name.endswith("_test.py")
    )


def _normalize_path(path: Path, cwd: Path) -> str:
    resolved = path.resolve()
    try:
        return resolved.relative_to(cwd.resolve()).as_posix()
    except ValueError:
        return str(resolved)


def expand_targets(raw_targets: Sequence[str], cwd: Path | None = None) -> list[str]:
    """Resolve file and directory targets into a unique, deterministic file list."""
    base = cwd if cwd is not None else Path.cwd()
    resolved_files: list[str] = []
    seen: set[str] = set()

    for raw in raw_targets:
        candidate = Path(raw)
        path = candidate if candidate.is_absolute() else base / candidate
        if not path.exists():
            raise ValueError(f"target does not exist: {raw}")
        if path.is_dir():
            discovered = sorted(
                p
                for p in path.rglob("*.py")
                if not (_SKIP_DIR_NAMES & set(p.parts)) and is_test_file(p)
            )
            for item in discovered:
                norm = _normalize_path(item, base)
                if norm in seen:
                    raise ValueError(f"duplicate test target: {norm}")
                seen.add(norm)
                resolved_files.append(norm)
        elif path.is_file():
            norm = _normalize_path(path, base)
            if norm in seen:
                raise ValueError(f"duplicate test target: {norm}")
            seen.add(norm)
            resolved_files.append(norm)
        else:
            raise ValueError(f"unsupported target type: {raw}")

    if not resolved_files:
        raise ValueError("no test files resolved from --targets")
    return resolved_files


def resolve_worker_count(
    workers: str,
    max_workers: int,
    file_count: int,
    cpu_count: int | None = None,
) -> int:
    """Resolve positive worker count bounded by file_count (and max_workers for auto)."""
    if file_count <= 0:
        raise ValueError("file_count must be positive")
    if max_workers <= 0:
        raise ValueError("max_workers must be positive")
    if workers == "auto":
        detected = cpu_count if cpu_count is not None else (os.cpu_count() or 1)
        requested = min(max_workers, max(1, detected))
    else:
        try:
            requested = int(workers)
        except ValueError as exc:
            raise ValueError(f"invalid --workers value: {workers!r}") from exc
        if requested <= 0:
            raise ValueError(f"--workers must be positive, got {requested}")
    return min(requested, file_count)


def partition_files(
    files: Sequence[str],
    workers: int,
    weights: Mapping[str, float] | None = None,
) -> list[list[str]]:
    """Deterministically pack files across workers using Longest Processing Time first."""
    if not files:
        raise ValueError("cannot partition empty file list")
    if workers <= 0:
        raise ValueError("workers must be positive")
    w_map = DEFAULT_FILE_WEIGHTS if weights is None else weights
    count = min(workers, len(files))
    buckets: list[list[str]] = [[] for _ in range(count)]
    loads = [0.0] * count

    ordered = sorted(files, key=lambda f: (-float(w_map.get(f, DEFAULT_FILE_WEIGHT)), f))
    for item in ordered:
        idx = min(range(count), key=lambda i: (loads[i], len(buckets[i]), i))
        buckets[idx].append(item)
        loads[idx] += float(w_map.get(item, DEFAULT_FILE_WEIGHT))

    # Preserve deterministic execution order within each worker.
    for bucket in buckets:
        bucket.sort()

    # Fail-closed partition invariant: every file appears exactly once.
    flattened = [f for bucket in buckets for f in bucket]
    if len(flattened) != len(files) or set(flattened) != set(files):
        raise RuntimeError("internal partition invariant violated")
    return buckets


def _split_opt_string(raw: str) -> list[str]:
    try:
        return shlex.split(raw)
    except ValueError:
        return raw.split()


def _extract_override_addopts(args: Sequence[str]) -> tuple[bool, list[str]]:
    """Return (has_addopts_override, tokens) from -o/--override-ini flags."""
    overridden = False
    tokens: list[str] = []
    i = 0
    while i < len(args):
        arg = args[i]
        val: str | None = None
        if arg in ("-o", "--override-ini") and i + 1 < len(args):
            val = args[i + 1]
            i += 2
        elif arg.startswith("-o") and len(arg) > 2:
            val = arg[2:]
            i += 1
        elif arg.startswith("--override-ini="):
            val = arg.split("=", 1)[1]
            i += 1
        else:
            i += 1
            continue
        key, sep, opt_val = val.partition("=")
        if sep and key.strip() == "addopts":
            overridden = True
            tokens = _split_opt_string(opt_val)
    return overridden, tokens


def _pyproject_addopts(cwd: Path | None) -> list[str]:
    if cwd is None:
        return []
    pyproject = cwd / "pyproject.toml"
    if not pyproject.is_file():
        return []
    try:
        data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return []
    raw = data.get("tool", {}).get("pytest", {}).get("ini_options", {}).get("addopts")
    if isinstance(raw, str):
        return _split_opt_string(raw)
    if isinstance(raw, list):
        return [str(item) for item in raw]
    return []


def coverage_enabled(
    pytest_args: Sequence[str],
    *,
    env: Mapping[str, str] | None = None,
    cwd: Path | None = None,
) -> bool:
    """Return True when effective pytest options request pytest-cov collection."""
    eff_env = os.environ if env is None else env
    addopts_env = _split_opt_string(eff_env.get("PYTEST_ADDOPTS", ""))
    overridden_env, override_tokens_env = _extract_override_addopts(addopts_env)
    overridden_cli, override_tokens_cli = _extract_override_addopts(pytest_args)

    tokens: list[str] = []
    if overridden_cli:
        tokens.extend(override_tokens_cli)
    elif overridden_env:
        tokens.extend(override_tokens_env)
    else:
        tokens.extend(_pyproject_addopts(cwd))
    tokens.extend(addopts_env)
    tokens.extend(pytest_args)

    if "--no-cov" in tokens:
        return False
    return any(arg == "--cov" or arg.startswith("--cov=") for arg in tokens)


def _extract_summary_line(log_text: str) -> str:
    lines = [line.strip() for line in log_text.splitlines() if line.strip()]
    for line in reversed(lines):
        if line.startswith("=") and line.endswith("=") and any(
            tok in line for tok in ("passed", "failed", "error", "skipped", "no tests ran")
        ):
            return line
    for line in reversed(lines):
        if any(
            tok in line for tok in ("passed", "failed", "error", "skipped", "no tests ran")
        ):
            return line
    return "(no summary line)"


def _combine_coverage(
    worker_cov_files: Sequence[Path],
    target_cov: Path,
    *,
    require_all: bool,
    cwd: Path,
) -> None:
    if target_cov.exists():
        target_cov.unlink()
    existing = [p for p in worker_cov_files if p.is_file()]
    if require_all and len(existing) != len(worker_cov_files):
        missing = [p.name for p in worker_cov_files if not p.is_file()]
        raise RuntimeError(
            f"missing worker coverage data file(s): {', '.join(missing)}"
        )
    if not existing:
        if require_all:
            raise RuntimeError("no worker coverage data files were produced")
        return

    env = dict(os.environ)
    env["COVERAGE_FILE"] = str(target_cov.resolve())
    proc = subprocess.run(
        [sys.executable, "-m", "coverage", "combine", *[str(p) for p in existing]],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        detail = (proc.stdout + "\n" + proc.stderr).strip()
        if require_all:
            raise RuntimeError(f"coverage combine failed (rc={proc.returncode}): {detail}")
        print(
            f"[shard-parallel] warning: coverage combine failed on failing shard: {detail}",
            file=sys.stderr,
        )
        return
    if require_all and not target_cov.is_file():
        raise RuntimeError(f"coverage combine did not create {target_cov}")


def _merge_timings(
    worker_timing_files: Sequence[Path],
    destination: Path,
    wall_seconds: float,
) -> None:
    try:
        destination.unlink(missing_ok=True)
    except OSError:
        pass
    merged: dict[str, float] = {}
    for path in worker_timing_files:
        if not path.is_file():
            print(
                f"[shard-parallel] warning: missing worker timing file {path.name}; skipping timings",
                file=sys.stderr,
            )
            return
        payload = json.loads(path.read_text(encoding="utf-8"))
        for file_key, secs in payload.get("seconds", {}).items():
            if file_key in merged:
                raise RuntimeError(f"duplicate file in worker timings: {file_key}")
            merged[file_key] = float(secs)

    data = {
        "python": f"{sys.version_info.major}.{sys.version_info.minor}",
        "session_seconds": wall_seconds,
        "seconds": dict(sorted(merged.items())),
    }
    try:
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    except OSError as exc:
        print(f"Could not save optional shard timings: {exc}", file=sys.stderr)


def _signal_worker_group(proc: subprocess.Popen[bytes], sig: int) -> None:
    """Signal a worker and its owned process group so descendants do not leak."""
    if os.name == "posix":
        try:
            os.killpg(proc.pid, sig)
            return
        except ProcessLookupError:
            return
        except PermissionError:
            pass
    if proc.poll() is None:
        if sig == signal.SIGKILL:
            proc.kill()
        else:
            proc.terminate()


def run_parallel(
    raw_targets: Sequence[str],
    pytest_args: Sequence[str],
    *,
    workers: str = "auto",
    max_workers: int = DEFAULT_MAX_WORKERS,
    shard_timings: Path | None = None,
    coverage_file: Path | None = None,
    cwd: Path | None = None,
) -> int:
    """Run pytest across parallel workers and combine logs, coverage, and timings."""
    base = cwd if cwd is not None else Path.cwd()
    files = expand_targets(raw_targets, cwd=base)
    worker_count = resolve_worker_count(workers, max_workers, len(files))
    buckets = partition_files(files, worker_count)
    use_cov = coverage_enabled(pytest_args, cwd=base)
    target_cov = (
        coverage_file
        if coverage_file is not None
        else Path(os.environ.get("COVERAGE_FILE") or ".coverage")
    )
    if not target_cov.is_absolute():
        target_cov = base / target_cov

    print(
        f"[shard-parallel] running {len(files)} file(s) across {worker_count} worker(s) "
        f"(cpu_count={os.cpu_count() or 1}, coverage={'on' if use_cov else 'off'})",
        flush=True,
    )

    workdir = Path(tempfile.mkdtemp(prefix="unitares-shard-"))
    procs: list[tuple[int, subprocess.Popen[bytes], Path, list[str], float]] = []
    worker_cov_files: list[Path] = []
    worker_timing_files: list[Path] = []
    interrupted = False

    def _terminate_children(_signum: int, _frame: object) -> None:
        nonlocal interrupted
        interrupted = True
        for _, proc, _, _, _ in list(procs):
            if proc.poll() is None:
                _signal_worker_group(proc, signal.SIGTERM)

    prev_sigterm = signal.getsignal(signal.SIGTERM)
    prev_sigint = signal.getsignal(signal.SIGINT)
    wall_start = time.monotonic()
    overall_rc = 0
    try:
        signal.signal(signal.SIGTERM, _terminate_children)
        signal.signal(signal.SIGINT, _terminate_children)

        for idx, bucket in enumerate(buckets):
            if interrupted:
                break
            log_path = workdir / f"worker-{idx}.log"
            agent_state_root = workdir / f"agent_state_w{idx}"
            agent_state_root.mkdir()
            env = dict(os.environ)
            # Isolate per-worker sentinel log and agent-state root without
            # altering TMPDIR (short default TMPDIR preserves AF_UNIX sun_path
            # socket bounds).
            env["SENTINEL_LOG_FILE"] = str(workdir / f"sentinel-w{idx}.log")
            env["UNITARES_TEST_AGENT_STATE_ROOT"] = str(agent_state_root)
            cmd: list[str] = [
                sys.executable,
                "-m",
                "pytest",
                *bucket,
                "-o",
                f"cache_dir={workdir / f'pytest_cache_w{idx}'}",
                *pytest_args,
            ]
            if use_cov:
                cov_path = workdir / f".coverage.w{idx}"
                env["COVERAGE_FILE"] = str(cov_path)
                worker_cov_files.append(cov_path)
            if shard_timings is not None:
                timing_path = workdir / f"timings-w{idx}.json"
                cmd.extend(
                    ["-p", "scripts.ci.shard_timing", f"--shard-timings={timing_path}"]
                )
                worker_timing_files.append(timing_path)

            with log_path.open("wb") as log_handle:
                proc = subprocess.Popen(
                    cmd,
                    cwd=base,
                    env=env,
                    stdout=log_handle,
                    stderr=subprocess.STDOUT,
                    start_new_session=(os.name == "posix"),
                )
            procs.append((idx, proc, log_path, bucket, time.monotonic()))
            if interrupted:
                if proc.poll() is None:
                    _signal_worker_group(proc, signal.SIGTERM)
                break

        pending = list(procs)
        completed: dict[int, tuple[int, int, float, int, Path]] = {}
        interrupt_deadline: float | None = None
        while pending:
            if interrupted:
                if interrupt_deadline is None:
                    interrupt_deadline = time.monotonic() + INTERRUPT_GRACE_SECONDS
                    for _, proc, _, _, _ in pending:
                        if proc.poll() is None:
                            _signal_worker_group(proc, signal.SIGTERM)
                elif time.monotonic() >= interrupt_deadline:
                    for _, proc, _, _, _ in pending:
                        if proc.poll() is None:
                            _signal_worker_group(proc, signal.SIGKILL)
            still_pending = []
            for entry in pending:
                w_idx, w_proc, w_log, w_bucket, w_started = entry
                w_rc = w_proc.poll()
                if w_rc is not None:
                    completed[w_idx] = (
                        w_idx,
                        w_rc,
                        time.monotonic() - w_started,
                        len(w_bucket),
                        w_log,
                    )
                else:
                    still_pending.append(entry)
            pending = still_pending
            if pending:
                time.sleep(0.05)

        results = [completed[idx] for idx, _, _, _, _ in procs]

        for _, rc, _, _, _ in results:
            if rc != 0 and overall_rc == 0:
                overall_rc = rc

        wall_elapsed = time.monotonic() - wall_start

        for idx, rc, elapsed, n_files, log_path in results:
            text = log_path.read_text(encoding="utf-8", errors="replace")
            summary = _extract_summary_line(text)
            print(
                f"[shard-parallel] worker {idx + 1}/{worker_count} "
                f"({n_files} files, {elapsed:.1f}s, rc={rc}): {summary}",
                flush=True,
            )

        for idx, rc, _, _, log_path in results:
            if rc != 0:
                print(
                    f"\n===== worker {idx + 1}/{worker_count} FAILED (rc={rc}) =====",
                    flush=True,
                )
                print(log_path.read_text(encoding="utf-8", errors="replace"), flush=True)

        print(
            f"[shard-parallel] finished {len(files)} file(s) in {wall_elapsed:.1f}s "
            f"(rc={overall_rc})",
            flush=True,
        )

        if interrupted:
            if shard_timings is not None:
                try:
                    shard_timings.unlink(missing_ok=True)
                except OSError:
                    pass
            return 130

        if use_cov:
            _combine_coverage(
                worker_cov_files,
                target_cov,
                require_all=(overall_rc == 0),
                cwd=base,
            )

        if shard_timings is not None:
            if overall_rc == 0:
                _merge_timings(worker_timing_files, shard_timings, wall_elapsed)
            else:
                try:
                    shard_timings.unlink(missing_ok=True)
                except OSError:
                    pass

        return overall_rc
    finally:
        for _, proc, _, _, _ in procs:
            if proc.poll() is None:
                _signal_worker_group(proc, signal.SIGTERM)
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    _signal_worker_group(proc, signal.SIGKILL)
                    proc.wait()
            elif interrupted:
                # Reap any descendant still alive in the worker's process group
                # after the worker exited abruptly on SIGTERM/SIGKILL.
                _signal_worker_group(proc, signal.SIGKILL)
        signal.signal(signal.SIGTERM, prev_sigterm)
        signal.signal(signal.SIGINT, prev_sigint)
        shutil.rmtree(workdir, ignore_errors=True)


def parse_args(argv: Sequence[str] | None = None) -> tuple[argparse.Namespace, list[str]]:
    raw = list(sys.argv[1:] if argv is None else argv)
    if "--" in raw:
        split = raw.index("--")
        own_args, pytest_args = raw[:split], raw[split + 1 :]
    else:
        own_args, pytest_args = raw, []

    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--workers",
        default="auto",
        help="Number of parallel pytest workers, or 'auto' (default: auto).",
    )
    parser.add_argument(
        "--max-workers",
        type=int,
        default=DEFAULT_MAX_WORKERS,
        help=f"Upper bound for --workers auto (default: {DEFAULT_MAX_WORKERS}).",
    )
    parser.add_argument(
        "--shard-timings",
        type=Path,
        default=None,
        help="Write merged per-file pytest timings JSON when all workers pass.",
    )
    parser.add_argument(
        "--coverage-file",
        type=Path,
        default=None,
        help="Destination combined coverage file (default: $COVERAGE_FILE or .coverage).",
    )
    parser.add_argument(
        "--targets",
        nargs="+",
        required=True,
        help="Test files and/or directories assigned to this shard.",
    )
    return parser.parse_args(own_args), pytest_args


def main(argv: Sequence[str] | None = None) -> int:
    args, pytest_args = parse_args(argv)
    try:
        return run_parallel(
            args.targets,
            pytest_args,
            workers=args.workers,
            max_workers=args.max_workers,
            shard_timings=args.shard_timings,
            coverage_file=args.coverage_file,
        )
    except (ValueError, RuntimeError) as exc:
        print(f"[shard-parallel] error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
