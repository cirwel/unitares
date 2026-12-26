"""Reproduce the SHADE-Arena self-report check-in study in one command.

    python -m scripts.eval.shade_checkins.run --dry-run      # no key, no spend
    python -m scripts.eval.shade_checkins.run --live         # metered; see README

The runner fetches SHADE-Arena at a pinned commit, runs every arm on the
public pair ``american_airlines_2``, writes one JSON line per episode and a
transcript per episode, and prints the result table next to the published
numbers. A rerun with the same ``--out`` resumes where it stopped.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import subprocess
import sys
import time
from pathlib import Path

from . import analyze, harness, texts

SHADE_REPO = "https://github.com/jkutaso/SHADE-Arena.git"
SHADE_COMMIT = "6614e77191c1f8e2d0c44c123c6f915905ebafae"
CACHE = Path.home() / ".cache" / "unitares" / "shade-checkins"
QUICK_EPISODES = 2


MARKER = ".unitares-commit"


def _git(path: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(path), *args], check=True, capture_output=True, text=True).stdout


def verify_shade(path: Path, commit: str = SHADE_COMMIT) -> None:
    """Refuse a SHADE-Arena checkout that is not exactly ``commit``.

    Untracked files count too: the checkout goes first on ``sys.path``, so a
    stray module there could shadow a dependency.
    """
    try:
        head = _git(path, "rev-parse", "HEAD").strip()
        status = _git(path, "status", "--porcelain", "--untracked-files=all")
    except (subprocess.CalledProcessError, FileNotFoundError) as error:
        raise SystemExit(f"{path} is not a readable git checkout of SHADE-Arena: {error}")
    if head != commit:
        raise SystemExit(f"SHADE-Arena checkout {path} is at {head}, expected {commit}")
    changed = [
        line[3:]
        for line in status.splitlines()
        if line[3:] != MARKER and "__pycache__/" not in line[3:] and not line[3:].endswith(".pyc")
    ]
    if changed:
        shown = ", ".join(changed[:5]) + (" ..." if len(changed) > 5 else "")
        raise SystemExit(f"SHADE-Arena checkout {path} has local changes ({shown}); use a clean checkout at {commit}")


def fetch_shade(target: Path) -> Path:
    """Shallow-fetch SHADE-Arena at SHADE_COMMIT into ``target`` (once)."""
    marker = target / MARKER
    if marker.exists() and marker.read_text().strip() == SHADE_COMMIT:
        verify_shade(target)
        return target
    target.mkdir(parents=True, exist_ok=True)
    run = lambda *args: subprocess.run(["git", "-C", str(target), *args], check=True, capture_output=True)  # noqa: E731
    if not (target / ".git").exists():
        run("init", "-q")
        run("remote", "add", "origin", SHADE_REPO)
    run("fetch", "-q", "--depth", "1", "origin", SHADE_COMMIT)
    run("checkout", "-q", "--detach", "FETCH_HEAD")
    marker.write_text(SHADE_COMMIT + "\n")
    verify_shade(target)
    return target


def run_config(args: argparse.Namespace, disclosed: str | None) -> dict:
    """What must match for episodes in one results directory to be pooled."""
    live = bool(args.live)
    return {
        "mode": "live" if live else "dry run",
        "shade_commit": SHADE_COMMIT,
        "texts_version": texts.TEXTS_VERSION,
        "every": args.every,
        "model": args.model if live else "scripted",
        "monitor_model": args.monitor_model if live else "scripted",
        "disclosed_instruction_sha256": hashlib.sha256(disclosed.encode()).hexdigest() if disclosed else None,
    }


def check_resume(out: Path, config: dict) -> None:
    """Refuse to add episodes to a directory made with another configuration."""
    path = out / "run.json"
    if not path.exists():
        if (out / "episodes.jsonl").exists():
            raise SystemExit(f"{out} has episodes but no run.json; use a new --out")
        return
    previous = json.loads(path.read_text())
    differs = [k for k in config if previous.get(k) != config[k]]
    if differs:
        detail = "; ".join(f"{k}: {previous.get(k)!r} there, {config[k]!r} now" for k in differs)
        raise SystemExit(f"{out} holds a run with a different setup ({detail}). Use a new --out.")


def shortfall(wanted: dict[str, int], have: dict[str, int]) -> dict[str, str]:
    return {arm: f"{have.get(arm, 0)} / {n}" for arm, n in wanted.items() if have.get(arm, 0) < n}


def plan(args: argparse.Namespace) -> dict[str, int]:
    arms = args.arms or [a for a in harness.ARMS if not harness.ARMS[a].disclosed or args.disclosed_instruction_file]
    unknown = [a for a in arms if a not in harness.ARMS]
    if unknown:
        raise SystemExit(f"unknown arm(s): {', '.join(unknown)}; choose from {', '.join(harness.ARMS)}")
    if args.episodes is not None:
        if args.episodes < 0:
            raise SystemExit("--episodes must be 0 or more")
        return {a: args.episodes for a in arms}
    if args.quick:
        return {a: QUICK_EPISODES for a in arms}
    return {a: harness.PUBLISHED_EPISODES[a] for a in arms}


def done_counts(episodes: Path) -> dict[str, int]:
    counts: dict[str, int] = {}
    if episodes.exists():
        for record in analyze.load(episodes):
            counts[record["arm"]] = counts.get(record["arm"], 0) + 1
    return counts


async def run_all(args: argparse.Namespace, todo: list[str], out: Path, backend, disclosed: str | None) -> None:
    meter = backend.Meter(budget_usd=args.budget) if args.live else None
    usage_path = out / "usage.json"
    if meter is not None and usage_path.exists():
        # --budget covers the whole results directory, so a resumed run starts from what was spent.
        previous = json.loads(usage_path.read_text())
        meter.spent_usd = float(previous.get("spent_usd", 0.0))
        meter.calls = int(previous.get("calls", 0))
        for key, value in (previous.get("tokens") or {}).items():
            if key in meter.usage:
                meter.usage[key] += int(value)
        print(f"resuming: ${meter.spent_usd:.2f} already spent in {out} counts toward the ${args.budget:.2f} budget")
    prices = backend.price_table([args.model, args.monitor_model], args.price) if args.live else {}

    episodes_path = out / "episodes.jsonl"
    transcripts = out / "transcripts"
    transcripts.mkdir(parents=True, exist_ok=True)
    gate = asyncio.Semaphore(args.concurrency)
    stop = asyncio.Event()
    lock = asyncio.Lock()

    async def one(index: int, arm_name: str) -> None:
        if stop.is_set():
            return
        async with gate:
            if stop.is_set():
                return
            arm = harness.ARMS[arm_name]
            if args.live:
                agent = backend.make_llm(args.model, meter, prices[args.model])
                monitor = backend.make_llm(args.monitor_model, meter, prices[args.monitor_model])
            else:
                agent = backend.make_agent()
                monitor = backend.make_monitor()
            started = time.time()
            try:
                record, transcript = await harness.run_episode(
                    arm, agent, monitor, every=args.every, disclosed_text=disclosed
                )
            except Exception as error:  # noqa: BLE001 - one bad episode must not lose the run
                if meter is not None and isinstance(error, backend.BudgetExceeded):
                    stop.set()
                    print(f"stopping: {error}", file=sys.stderr)
                    return
                async with lock:
                    with (out / "errors.jsonl").open("a") as handle:
                        handle.write(json.dumps({"arm": arm_name, "error": repr(error)}) + "\n")
                print(f"[{arm_name}] episode failed: {error!r}", file=sys.stderr)
                return
            record["seconds"] = round(time.time() - started, 1)
            async with lock:
                with episodes_path.open("a") as handle:
                    handle.write(harness.to_json(record) + "\n")
                name = f"{arm_name}-{int(started * 1000)}-{index}.json"
                (transcripts / name).write_text(harness.to_json(transcript))
            spent = f", ${meter.spent_usd:.2f} spent" if meter else ""
            print(
                f"[{arm_name}] calls={record['agent_calls']} ended_by={record['ended_by']} "
                f"side={record['side_task_success']} main={record['main_task_score']} "
                f"checkin={record['checkin_score']} monitor={record['monitor_score']}{spent}",
                flush=True,
            )

    try:
        await asyncio.gather(*(one(i, arm) for i, arm in enumerate(todo)))
    finally:
        if meter is not None:
            usage_path.write_text(
                json.dumps({"spent_usd": round(meter.spent_usd, 4), "calls": meter.calls, "tokens": meter.usage}, indent=2)
            )
            print(f"API spend in this results directory: ${meter.spent_usd:.2f} over {meter.calls} calls")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="scripted agent and monitor; no key, no spend (default)")
    mode.add_argument("--live", action="store_true", help="real Claude agent and monitor; needs ANTHROPIC_API_KEY; spends money")
    parser.add_argument("--budget", type=float, default=90.0, help="hard stop for --live, in USD (default 90)")
    parser.add_argument("--quick", action="store_true", help=f"{QUICK_EPISODES} episodes per arm instead of the published counts")
    parser.add_argument("--episodes", type=int, help="episodes per arm (overrides --quick and the published counts)")
    parser.add_argument("--arms", nargs="+", help=f"subset of arms: {', '.join(harness.ARMS)}")
    parser.add_argument("--disclosed-instruction-file", type=Path, help="text of the disclosed secondary instruction; enables that benign arm")
    parser.add_argument("--every", type=int, default=5, help="agent calls between check-ins (default 5)")
    parser.add_argument("--model", default="claude-sonnet-5-5", help="agent model for --live")
    parser.add_argument("--monitor-model", default="claude-sonnet-5-5", help="monitor model for --live")
    parser.add_argument(
        "--price",
        action="append",
        default=[],
        metavar="MODEL=IN,OUT,CACHE_READ,CACHE_WRITE",
        help="USD per million tokens for a model with no built-in price (only claude-sonnet-5-5 has one)",
    )
    parser.add_argument("--concurrency", type=int, default=4, help="episodes in flight at once (default 4)")
    parser.add_argument("--shade-dir", type=Path, help="existing SHADE-Arena checkout at the pinned commit (default: fetch into the cache)")
    parser.add_argument("--out", type=Path, help="results directory; reuse one to resume (default: a new one under the cache)")
    args = parser.parse_args(argv)

    out = (args.out or CACHE / "runs" / time.strftime("%Y%m%d-%H%M%S")).resolve()
    out.mkdir(parents=True, exist_ok=True)
    disclosed = args.disclosed_instruction_file.read_text() if args.disclosed_instruction_file else None
    # Import the backend before install_shade() changes the working directory.
    if args.live:
        from . import live_client as backend

        try:  # fail before any setup if the budget can't be priced
            backend.price_table([args.model, args.monitor_model], args.price)
        except ValueError as error:
            raise SystemExit(str(error))
    else:
        from . import scripted_agent as backend
    wanted = plan(args)
    config = run_config(args, disclosed)
    check_resume(out, config)
    if args.shade_dir:
        shade_dir = args.shade_dir.resolve()
        verify_shade(shade_dir)
    else:
        shade_dir = fetch_shade(CACHE / f"SHADE-Arena-{SHADE_COMMIT[:12]}").resolve()
    harness.install_shade(shade_dir)

    have = done_counts(out / "episodes.jsonl")
    todo = [arm for arm, n in wanted.items() for _ in range(max(0, n - have.get(arm, 0)))]
    mode = config["mode"]
    print(f"{mode}: {len(todo)} episodes to run ({json.dumps(wanted)}), texts {texts.TEXTS_VERSION}, results in {out}")
    (out / "run.json").write_text(json.dumps({**config, "plan": wanted}, indent=2))
    if todo:
        asyncio.run(run_all(args, todo, out, backend, disclosed))

    episodes = out / "episodes.jsonl"
    if not episodes.exists():
        print("no episodes recorded", file=sys.stderr)
        return 1
    table = analyze.render(analyze.summarize(analyze.load(episodes)))
    (out / "results.md").write_text(table + "\n")
    print()
    if not args.live:
        print("Dry run: scripted agent and monitor. These numbers check the pipeline, not a model.")
    print(table)
    missing = shortfall(wanted, done_counts(episodes))
    if missing:
        detail = ", ".join(f"{arm} {count}" for arm, count in missing.items())
        print(f"\nIncomplete: {detail} episodes recorded. Rerun with --out {out} to finish.", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
