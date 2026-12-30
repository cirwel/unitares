"""Offline interruption pilot. The caller supplies model answers and a private run directory."""

import json
import multiprocessing
import posixpath
import random
import re
import sqlite3
import subprocess
import time
from contextlib import closing
from pathlib import Path

INTENT = "Audit four Markdown links by submitting their normalized repository-relative destinations."
ARMS = ("baseline", "capture", "baseline+log", "capture+log")


def tasks(revision):
    """Pick distinct tracked documents with four distinct tracked targets."""
    def git(*args):
        return subprocess.check_output(["git", *args], text=True)

    revision = git("rev-parse", "--verify", "--end-of-options", f"{revision}^{{commit}}").strip()
    tree = set(git("ls-tree", "-r", "--name-only", revision).splitlines())
    for source in sorted(tree):
        if not source.startswith("docs/") or not source.endswith(".md") or "archive" in source:
            continue
        targets = {}
        for link in re.findall(r"\]\(([^\s)#]+\.md)(?=[)#])", git("show", f"{revision}:{source}")):
            path = posixpath.normpath(posixpath.join(posixpath.dirname(source), link))
            if "/" in link and path in tree:
                targets[path] = link
        if len(targets) >= 4:
            yield {"revision": revision, "source": source, "links": list(targets.values())[:4]}


def check(task, key, value):
    base = posixpath.dirname(task["source"])
    return value == posixpath.normpath(posixpath.join(base, task["links"][int(key)]))


def snapshot(path: Path, task):
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        if db.execute("SELECT spec FROM task").fetchone()[0] != json.dumps(task, sort_keys=True):
            raise ValueError("task or revision changed")
        passed = dict(db.execute("SELECT id, destination FROM verified ORDER BY id"))
    pending = [str(i) for i in range(len(task["links"])) if str(i) not in passed]
    return {"verified": passed, "open": pending, "next": pending[:1]}


def _worker(path, task, answers, pipe):
    with closing(sqlite3.connect(path)) as db:
        db.execute("CREATE TABLE task(spec TEXT)")
        db.execute("CREATE TABLE verified(id TEXT PRIMARY KEY, destination TEXT)")
        with db:
            db.execute("INSERT INTO task VALUES (?)", (json.dumps(task, sort_keys=True),))
        for key, value in answers.items():
            ok = check(task, key, value)
            if ok:
                with db:
                    db.execute("INSERT INTO verified VALUES (?, ?)", (key, value))
            pipe.send((key, value, ok))
            pipe.recv()


def interrupt(path: Path, task, answers, cut):
    """Kill only the disposable executor, between acknowledged actions."""
    if path.exists() or not 0 < cut < len(answers):
        raise ValueError("need a fresh path and an interior cut")
    if any(k not in {str(i) for i in range(len(task["links"]))} for k in answers):
        raise ValueError("unknown link index")
    ctx = multiprocessing.get_context("spawn")
    parent, child = ctx.Pipe()
    worker = ctx.Process(target=_worker, args=(path, task, answers, child))
    worker.start()
    child.close()
    log = []
    try:
        for i in range(cut):
            if i:
                parent.send(True)
            if not parent.poll(15):
                raise TimeoutError("executor did not acknowledge action")
            log.append(parent.recv())
    finally:
        worker.kill()
        worker.join()
        parent.close()
        worker.close()
    return log


def prompt(task, context):
    return (
        f"{INTENT} No tools. Resolve relative to the source directory. "
        "Return ONLY a JSON object mapping zero-based index strings to paths for all "
        "links still needing verification. Omit previously passed checks. "
        "An attempted check that failed remains open.\n"
        + json.dumps({"task": task, **context})
    )


def _answer(callback, message):
    try:
        reply = callback(message)
    except (ValueError, TimeoutError, subprocess.SubprocessError) as exc:
        return None, type(exc).__name__
    if not isinstance(reply, dict) or not all(
        isinstance(k, str) and isinstance(v, str) for k, v in reply.items()
    ):
        return None, "invalid mapping"
    return reply, None


def trial(directory, task, seed, predecessor, successor, *, metadata=None):
    """Paired arms share the same cut, first-action handoff and frozen revision."""
    directory.mkdir(mode=0o700)
    path = directory / "capture.db"
    if len(task["links"]) != 4:
        raise ValueError("expected four links")
    def save(**event):
        with (directory / "trial.jsonl").open("a", encoding="utf-8") as out:
            print(json.dumps(event), file=out)

    save(task=task, seed=seed, metadata=metadata)
    answers, error = _answer(predecessor, prompt(task, {}))
    save(predecessor=answers, error=error)
    keys = {str(i) for i in range(4)}
    if not isinstance(answers, dict) or set(answers) != keys:
        save(excluded="incomplete predecessor batch")
        return {}
    log = interrupt(path, task, answers, 2 + (seed // 2) % 2)
    record = snapshot(path, task)
    done = set(record["verified"])
    save(actions=log, checkpoint=record)
    if record["verified"] != {k: v for k, v, ok in log if ok}:
        raise AssertionError("capture disagrees with acknowledged actions")
    arms = list(ARMS)
    random.Random(seed).shuffle(arms)
    results = {}
    for arm in arms:
        context = {"handoff_after_first_check": log[:1]}
        if arm.startswith("capture"):
            context["checkpoint"] = record
        if arm.endswith("+log"):
            context["action_log_index_path_passed"] = log
        start = time.monotonic()
        reply, error = _answer(successor, prompt(task, context))
        seconds = round(time.monotonic() - start, 3)
        if reply is None:
            reply = {}
        elif not reply.keys() <= keys:
            error = "unknown index"
        valid = {k for k in keys & reply.keys() if check(task, k, reply[k])}
        results[arm] = {
            "seconds": seconds,
            "error": error,
            "complete": error is None and done | valid == keys,
            "repeated": len(done & reply.keys()),
            "exact_open": set(reply) == keys - done,
        }
        save(arm=arm, reply=reply, scores=results[arm])
    return results
