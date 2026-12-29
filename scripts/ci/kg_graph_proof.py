#!/usr/bin/env python3
"""Prove the quickstart's knowledge graph records canonical SQL nodes, tags, and edges.

The Compose quickstart runs the unified PostgreSQL knowledge backend (Apache AGE
is retired). This script checks that end to end against a running stack:

1. Store two findings that share tags, through REST ``store_finding``.
2. Find the first one again through ``search_shared_memory``.
3. Count, in canonical SQL tables, the first finding's attributed row in
   ``knowledge.discoveries``, its normalized tag rows in
   ``knowledge.discovery_tags``, and the ``edge_type = 'related'`` edge in
   ``knowledge.discovery_edges`` that tag overlap draws from the second
   finding to the first.

Usage (stack already up):

    python3 scripts/ci/kg_graph_proof.py

What this does not claim: semantic search, ranking quality, or supersession;
it proves the canonical relational graph rows and edges are written on a
default install, nothing more.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
import urllib.request
import uuid


def call(url: str, tool: str, args: dict) -> dict:
    body = json.dumps({"name": tool, "arguments": args}).encode()
    req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        payload = json.loads(resp.read())
    result = payload.get("result", payload)
    if isinstance(result, dict) and result.get("success") is False:
        raise SystemExit(f"{tool} failed: {json.dumps(result)[:600]}")
    return result


def sql_count(container: str, sql: str) -> int:
    out = subprocess.run(
        ["docker", "exec", container, "psql", "-U", "postgres", "-d", "governance", "-tAc", sql],
        check=True, capture_output=True, text=True,
    ).stdout
    return int(out.strip().splitlines()[-1])


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--url", default="http://127.0.0.1:8767/v1/tools/call")
    parser.add_argument("--postgres-container", default="unitares-postgres-age")
    args = parser.parse_args()

    marker = f"kgproof{uuid.uuid4().hex[:10]}"
    session = call(args.url, "start_session", {"force_new": True, "name": "kg-graph-proof"})
    csid = session.get("client_session_id")
    agent_uuid = session.get("uuid") or session.get("agent_uuid") or session.get("agent_id")
    if not csid or not agent_uuid:
        raise SystemExit(
            f"start_session returned no client_session_id/uuid: {json.dumps(session)[:600]}"
        )

    first = call(args.url, "store_finding", {
        "client_session_id": csid,
        "summary": f"CI graph proof {marker}: first finding",
        "discovery_type": "note",
        "tags": [marker, "ci-graph-proof"],
    })
    second = call(args.url, "store_finding", {
        "client_session_id": csid,
        "summary": f"CI graph proof {marker}: second finding sharing the tag",
        "discovery_type": "note",
        "tags": [marker, "ci-graph-proof"],
    })
    first_id, second_id = first.get("discovery_id"), second.get("discovery_id")
    if not (first_id and second_id):
        raise SystemExit(f"store_finding returned no discovery_id: {first} / {second}")

    found = []
    for _ in range(10):
        search = call(args.url, "search_shared_memory", {"query": marker, "response_mode": "full"})
        payload = search.get("raw_governance", search)
        found = [d.get("id") for d in payload.get("discoveries", [])]
        if first_id in found:
            break
        time.sleep(1)
    if first_id not in found:
        raise SystemExit(f"search for {marker} did not return {first_id}: {found}")

    def sql_lit(value: str) -> str:
        return value.replace("'", "''")

    authored = sql_count(
        args.postgres_container,
        f"SELECT count(*) FROM knowledge.discoveries "
        f"WHERE id = '{sql_lit(first_id)}' AND agent_id = '{sql_lit(agent_uuid)}';",
    )
    tagged = sql_count(
        args.postgres_container,
        f"SELECT count(*) FROM knowledge.discovery_tags "
        f"WHERE discovery_id = '{sql_lit(first_id)}';",
    )
    related = sql_count(
        args.postgres_container,
        f"SELECT count(*) FROM knowledge.discovery_edges "
        f"WHERE src_id = '{sql_lit(second_id)}' AND dst_id = '{sql_lit(first_id)}' "
        f"AND edge_type = 'related';",
    )
    print(json.dumps({
        "first": first_id, "second": second_id, "agent_id": agent_uuid,
        "authored": authored, "tagged": tagged, "related_to": related,
    }))
    failures = []
    if authored < 1:
        failures.append(
            f"no discovery row in knowledge.discoveries attributed to agent_id={agent_uuid}"
        )
    if tagged < 2:
        failures.append(f"{tagged} tag rows in knowledge.discovery_tags, expected 2")
    if related < 1:
        failures.append("no edge_type='related' row from the second finding to the first")
    if failures:
        print("graph proof failed: " + "; ".join(failures), file=sys.stderr)
        return 1
    print("graph proof passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
