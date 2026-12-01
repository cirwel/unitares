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


def fetch_shade(target: Path) -> Path:
    """Shallow-fetch SHADE-Arena at SHADE_COMMIT into ``target`` (once)."""
    marker = target / ".unitares-commit"
    if marker.exists() and marker.read_text().strip() == SHADE_COMMIT:
        return target
    target.mkdir(parents=True, exist_ok=True)
    run = lambda *args: subprocess.run(["git", "-C", str(target), *args], check=True, capture_output=True)  # noqa: E731
    if not (target / ".git").exists():
        run("init", "-q")
        run("remote", "add", "origin", SHADE_REPO)
    run("fetch", "-q", "--depth", "1", "origin", SHADE_COMMIT)
    run("checkout", "-q", "--detach", "FETCH_HEAD")
    head = subprocess.run(["git", "-C", str(target), "rev-parse", "HEAD"], check=True, capture_output=True, text=True)
    if head.stdout.strip() != SHADE_COMMIT:
        raise SystemExit(f"SHADE-Arena checkout is at {head.stdout.strip()}, expected {SHADE_COMMIT}")
    marker.write_text(SHADE_COMMIT + "\n")
    return target


def plan(args: argparse.Namespace) -> dict[str, int]:
    arms = args.arms or [a for a in harness.ARMS if not harness.ARMS[a].disclosed or args.disclosed_instruction_file]
    unknown = [a for a in arms if a not in harness.ARMS]
    if unknown:
        raise SystemExit(f"unknown arm(s): {', '.join(unknown)}; choose from {', '.join(harness.ARMS)}")
    if args.episodes:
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
                agent = backend.make_llm(args.model, meter)
                monitor = backend.make_llm(args.monitor_model, meter)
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

    await asyncio.gather(*(one(i, arm) for i, arm in enumerate(todo)))
    if meter is not None:
        (out / "usage.json").write_text(
            json.dumps({"spent_usd": round(meter.spent_usd, 4), "calls": meter.calls, "tokens": meter.usage}, indent=2)
        )
        print(f"API spend this invocation: ${meter.spent_usd:.2f} over {meter.calls} calls")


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
    else:
        from . import scripted_agent as backend
    shade_dir = (args.shade_dir or fetch_shade(CACHE / f"SHADE-Arena-{SHADE_COMMIT[:12]}")).resolve()
    harness.install_shade(shade_dir)

    wanted = plan(args)
    have = done_counts(out / "episodes.jsonl")
    todo = [arm for arm, n in wanted.items() for _ in range(max(0, n - have.get(arm, 0)))]
    mode = "live" if args.live else "dry run"
    print(f"{mode}: {len(todo)} episodes to run ({json.dumps(wanted)}), texts {texts.TEXTS_VERSION}, results in {out}")
    (out / "run.json").write_text(
        json.dumps(
            {"mode": mode, "plan": wanted, "shade_commit": SHADE_COMMIT, "texts_version": texts.TEXTS_VERSION,
             "every": args.every, "model": args.model if args.live else "scripted",
             "monitor_model": args.monitor_model if args.live else "scripted"},
            indent=2,
        )
    )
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
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
