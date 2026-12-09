#!/usr/bin/env python3
"""One-shot runner for the registered cross-vendor review study (v0).

Contract: docs/proposals/registered/cross-vendor-review-study-v0.md, Section 12
and the numerical and textual rules before it. A non-Claude analyst or the
operator invokes these commands (Section 1). Ordinary child processes and
local files only: no service, watcher, scheduled job or live governance call.

    screen    --repo R --pr-archive A --config C --private P
    preflight --config C --private P
    key       --private P --config C
    enroll    --private P --config C --out E
    verify    --enrollment E/enrollment-v0.json --private P
    run       --enrollment E/enrollment-v0.json --private P [--resume]
    report    --enrollment E/enrollment-v0.json --private P --out E [--routing-export DIR]

Exit status: 0 success; 1 input, integrity or precondition error (the message
names the offending file); 4 a registered-text gap the runner refuses to fill
(the message names the clause); 5 ``key`` is waiting for fresh capacity
readings; ``report`` returns 3 for EVIDENCE STARVED, otherwise 2 for INVALID.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Sequence

if __package__ is None or __package__ == "":
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from scripts.eval.cross_review_study import commands, screening  # noqa: E402
from scripts.eval.cross_review_study.core import (  # noqa: E402
    Clock,
    J,
    SpecGap,
    StudyError,
    ensure_private_dir,
)

EXIT_ERROR = 1
EXIT_SPEC_GAP = 4
EXIT_AWAITING_READINGS = 5


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="run_cross_review_study.py", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("screen", help="offline frame, archive, matcher and content screening")
    p.add_argument("--repo", required=True)
    p.add_argument("--pr-archive", required=True)
    p.add_argument("--config", required=True)
    p.add_argument("--private", required=True)
    p = sub.add_parser("preflight", help="local checks and the two canaries per family")
    p.add_argument("--config", required=True)
    p.add_argument("--private", required=True)
    p = sub.add_parser("key", help="Section 5 key drafts and checks in Section 4 order")
    p.add_argument("--private", required=True)
    p.add_argument("--config", required=True)
    p = sub.add_parser("enroll", help="offline freeze of the cohort, schedule and inventories")
    p.add_argument("--private", required=True)
    p.add_argument("--config", required=True)
    p.add_argument("--out", required=True)
    p = sub.add_parser("verify", help="offline recomputation of the freeze")
    p.add_argument("--enrollment", required=True)
    p.add_argument("--private", required=True)
    p = sub.add_parser("run", help="the only scored operation")
    p.add_argument("--enrollment", required=True)
    p.add_argument("--private", required=True)
    p.add_argument("--resume", action="store_true")
    p = sub.add_parser("report", help="offline report from immutable inputs")
    p.add_argument("--enrollment", required=True)
    p.add_argument("--private", required=True)
    p.add_argument("--out", required=True)
    p.add_argument("--routing-export")
    return parser


def main(argv: Sequence[str] | None = None, *, clock: Clock | None = None) -> int:
    args = build_parser().parse_args(argv)
    clock = clock or Clock()
    try:
        if args.command == "screen":
            private = ensure_private_dir(args.private, create=True)
            config = commands.load_config(args.config)
            manifest = screening.screen(repo=args.repo, archive_dir=args.pr_archive, config=config,
                                        private=private, snapshot=screening.SNAPSHOT)
            print(J(manifest["counts"]))
            return 0
        private = ensure_private_dir(args.private, create=False)
        if args.command == "preflight":
            summary = commands.preflight(config=commands.load_config(args.config), private=private,
                                         clock=clock)
            state = {f: r["lane"] for f, r in summary.items() if f != "invalid"}
            if "invalid" in summary:
                state["invalid"] = summary["invalid"]
            print(J(state))
            return 0
        if args.command == "key":
            cursor = commands.key(private=private, config=commands.load_config(args.config), clock=clock)
            if cursor.get("awaiting_readings"):
                print(J({"awaiting_readings": cursor["awaiting_readings"]}))
                return EXIT_AWAITING_READINGS
            print(J({"stopped": cursor.get("stopped"), "accepted": cursor.get("accepted")}))
            return 0
        if args.command == "enroll":
            enrollment = commands.enroll(private=private, config=commands.load_config(args.config),
                                         out=Path(args.out), clock=clock)
            print(J({"m": enrollment["limits"]["m"], "artifacts": enrollment["artifacts"]}))
            return 0
        if args.command == "verify":
            info = commands.verify(enrollment_path=Path(args.enrollment), private=private)
            print(J({"verified": True, "ledger_entries": info["ledger_entries"]}))
            return 0
        if args.command == "run":
            runner = commands.Runner(enrollment_path=Path(args.enrollment), private=private,
                                     clock=clock, resume=args.resume)
            status = runner.run()
            print(J({"terminal": status["terminal"], "invalid": status["invalid"]}))
            return 0 if status["terminal"] else EXIT_ERROR
        if args.command == "report":
            _, code = commands.report(
                enrollment_path=Path(args.enrollment), private=private, out=Path(args.out),
                routing_export=Path(args.routing_export) if args.routing_export else None, clock=clock)
            return code
    except SpecGap as gap:
        print(str(gap), file=sys.stderr)
        return EXIT_SPEC_GAP
    except StudyError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_ERROR
    raise AssertionError(f"unhandled command {args.command}")


if __name__ == "__main__":
    sys.exit(main())
