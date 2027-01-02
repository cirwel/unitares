#!/usr/bin/env python3
"""Check search by meaning on a running default install, with the real model.

1. The model this server downloaded, run on NumPy, gives the vectors
   sentence-transformers gives (reference values below).
2. Findings searched for in other words are found. Twelve findings, each asked
   for without its own key words; at least seven must come back in the top three.
   Ten did when this was written, and word search alone finds two.

If the model host cannot be reached or is too slow, it says so as a warning and
passes: that is not a fault in the change under test. A wrong digest, a missing
file or a model that does not load fails.

    python scripts/ci/meaning_search_check.py --url http://127.0.0.1:8767 --models HOME/models
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

NEEDED, WAIT_S = 7, 120
NO_MODEL = ("could not download the search model", "downloading the search model")
BROKEN = "could not use the search model"

# The first six numbers from sentence-transformers for the pinned model revision.
REFERENCE = {
    "Login cookies vanish after deploy": (0.019670, 0.015295, -0.017897, -0.030416, 0.017161, -0.080720),
    "Déjà vu: Ωmega ΟΔΟΣ, 日本語 and 🎉!": (-0.053051, 0.088474, 0.109865, -0.016369, -0.039511, 0.011740),
    "long text about databases and retries " * 80: (0.029532, -0.049866, -0.013316, 0.005554, -0.000962, 0.002210),
}

FINDINGS = [
    ("Login cookies vanish after deploy", "session signing key regenerated on boot",
     "people get signed out whenever we ship"),
    ("asyncpg pool exhausted under retry storm", "25 slots taken by hung queries",
     "cannot obtain database connections when traffic spikes"),
    ("Cron job ran twice after clock change", "DST shift repeated 01:30",
     "task duplicated because of daylight saving"),
    ("Webhook signature mismatch", "body re-serialised before HMAC",
     "incoming callbacks rejected as unauthentic"),
    ("Large CSV upload runs out of memory", "whole file read into a string",
     "big spreadsheet import crashes the process"),
    ("Search index stale after bulk delete", "tombstones never compacted",
     "removed items still show up in results"),
    ("Rate limiter counts retries as new calls", "client blocked at half its quota",
     "throttled too early when requests are repeated"),
    ("Migration 41 locked the orders table", "ALTER with default rewrote rows",
     "schema change made checkout freeze"),
    ("Emoji truncated in display names", "column sized in bytes",
     "special characters get cut off in usernames"),
    ("CI passes locally but fails on Linux", "case-insensitive filenames on macOS",
     "build breaks on server though fine on my laptop"),
    ("TLS certificate expired on staging", "renewal hook lacked permission",
     "https stopped working on the test site"),
    ("Thumbnail worker leaks file handles", "images opened without close",
     "picture resizing eventually stops with too many open files"),
]


def first(value, key):
    if isinstance(value, dict):
        if value.get(key) is not None:
            return value[key]
        value = list(value.values())
    if isinstance(value, list):
        for item in value:
            found = first(item, key)
            if found is not None:
                return found
    return None


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", required=True)
    parser.add_argument("--models", required=True)
    args = parser.parse_args()

    def call(tool, **arguments):
        request = urllib.request.Request(
            f"{args.url}/v1/tools/call", data=json.dumps({"name": tool, "arguments": arguments}).encode(),
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(request, timeout=60) as reply:
            return json.load(reply).get("result") or {}

    session = first(call("start_session", name="meaning-search-check", force_new=True), "client_session_id")
    for summary, details, _ in FINDINGS:
        stored = call("knowledge", action="store", client_session_id=session, summary=summary,
                      details=details, discovery_type="insight", tags=["meaning-search-check"])
        if stored.get("success") is not True:
            print(f"::error::could not store a finding: {json.dumps(stored)[:300]}")
            return 1

    # The reply says why search is on words alone, so it also tells when to stop waiting.
    deadline = time.monotonic() + WAIT_S
    while True:
        found = 0
        missed = []
        for summary, _, question in FINDINGS:
            reply = call("knowledge", action="search", query=question, limit=3, client_session_id=session)
            if any(row.get("summary") == summary for row in reply.get("discoveries", [])[:3]):
                found += 1
            else:
                missed.append(summary)
        why = str(reply.get("search_degraded_message") or first(reply, "search_degraded_message") or "")
        if found >= NEEDED or time.monotonic() > deadline or NO_MODEL[0] in why or BROKEN in why:
            break
        time.sleep(2)
    print(f"found by meaning: {found} of {len(FINDINGS)}; missed: {missed}")
    if found < NEEDED and any(reason in why for reason in NO_MODEL):
        print(f"::warning::search by meaning was not checked: {why}")
        return 0
    if found < NEEDED:
        print(f"::error::needs {NEEDED}. {why}")
        return 1

    os.environ["UNITARES_EMBEDDING_MODEL_DIR"] = args.models
    from src import local_embedding_model

    local_embedding_model.prepare()
    for text, expected in REFERENCE.items():
        got = local_embedding_model.get_model().encode(text)[:len(expected)]
        if max(abs(float(a) - b) for a, b in zip(got, expected)) > 1e-4:
            print(f"::error::vector differs from sentence-transformers for {text!r}: {got.tolist()}")
            return 1
    print(f"{len(REFERENCE)} reference vectors match")
    return 0


if __name__ == "__main__":
    sys.exit(main())
