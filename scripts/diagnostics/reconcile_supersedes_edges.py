#!/usr/bin/env python3
"""Reconcile Apache AGE SUPERSEDES edges against canonical SQL knowledge.discovery_edges.

Dry-run by default: reports exact set diffs between governance_graph."SUPERSEDES"
and knowledge.discovery_edges (edge_type='supersedes'), older endpoints whose
status is not 'superseded', and status='superseded' rows lacking any incoming
replacement edge or reply.

With --apply, idempotently backfills missing AGE edges into
knowledge.discovery_edges without altering any discovery status.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
from typing import Any, Dict, List, Optional, Set, Tuple

import asyncpg


DEFAULT_DB_URL = "postgresql://localhost:5432/governance"
DEFAULT_AGE_GRAPH = "governance_graph"
_GRAPH_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _validated_graph_name(graph_name: Optional[str] = None) -> str:
    raw = (graph_name or os.getenv("DB_AGE_GRAPH") or DEFAULT_AGE_GRAPH).strip()
    if not _GRAPH_NAME_RE.fullmatch(raw):
        raise ValueError(f"Invalid AGE graph identifier: {raw!r}")
    return raw


async def supersession_gaps(
    conn: asyncpg.Connection, pairs: Set[Tuple[str, str]]
) -> tuple[list[dict[str, str]], list[str]]:
    """Inspect exactly the supplied replacement links, including typed-reply fallback."""
    all_dst_ids = sorted({dst for _, dst in pairs})
    non_superseded_targets: List[Dict[str, str]] = []
    if all_dst_ids:
        target_rows = await conn.fetch(
            """
            SELECT id, status
            FROM knowledge.discoveries
            WHERE id = ANY($1::text[]) AND status IS DISTINCT FROM 'superseded'
            ORDER BY created_at ASC, id ASC
            """,
            all_dst_ids,
        )
        non_superseded_targets = [
            {"discovery_id": r["id"], "status": r["status"]} for r in target_rows
        ]

    superseded_rows = await conn.fetch(
        """
        SELECT d.id, d.created_at
        FROM knowledge.discoveries d
        WHERE d.status = 'superseded'
          AND NOT EXISTS (
              SELECT 1 FROM knowledge.discoveries reply
              WHERE reply.response_to_id = d.id
                AND reply.response_type = 'supersedes'
          )
        ORDER BY d.created_at ASC, d.id ASC
        """
    )
    covered_dst_ids = {dst for _, dst in pairs}
    unresolved_superseded_ids = [
        r["id"] for r in superseded_rows if r["id"] not in covered_dst_ids
    ]
    return non_superseded_targets, unresolved_superseded_ids


async def reconcile_supersedes(
    db_url: str,
    *,
    apply: bool = False,
    graph_name: Optional[str] = None,
) -> Dict[str, Any]:
    graph = _validated_graph_name(graph_name)
    conn = await asyncpg.connect(db_url)
    try:
        has_age = bool(
            await conn.fetchval(
                f"""
                SELECT to_regclass('"{graph}"."SUPERSEDES"') IS NOT NULL
                   AND to_regclass('"{graph}"."Discovery"') IS NOT NULL
                """
            )
        )

        age_pairs: Set[Tuple[str, str]] = set()
        if has_age:
            age_rows = await conn.fetch(
                f"""
                SELECT DISTINCT
                    newer.properties::text::jsonb ->> 'id' AS src_id,
                    older.properties::text::jsonb ->> 'id' AS dst_id
                FROM "{graph}"."SUPERSEDES" s
                JOIN "{graph}"."Discovery" newer ON newer.id::text = s.start_id::text
                JOIN "{graph}"."Discovery" older ON older.id::text = s.end_id::text
                """
            )
            age_pairs = {
                (r["src_id"], r["dst_id"])
                for r in age_rows
                if r["src_id"] and r["dst_id"]
            }

        sql_rows = await conn.fetch(
            """
            SELECT src_id, dst_id
            FROM knowledge.discovery_edges
            WHERE edge_type = 'supersedes'
            """
        )
        sql_pairs: Set[Tuple[str, str]] = {
            (r["src_id"], r["dst_id"]) for r in sql_rows if r["src_id"] and r["dst_id"]
        }

        age_only = sorted(age_pairs - sql_pairs)
        sql_only = sorted(sql_pairs - age_pairs)

        applied = 0
        skipped_missing_endpoints: List[Tuple[str, str]] = []
        if apply and age_only:
            async with conn.transaction():
                all_ids = sorted({did for pair in age_only for did in pair})
                found_rows = await conn.fetch(
                    "SELECT id, agent_id FROM knowledge.discoveries WHERE id = ANY($1::text[])",
                    all_ids,
                )
                found = {r["id"]: r["agent_id"] for r in found_rows}
                valid = []
                for src_id, dst_id in age_only:
                    if src_id in found and dst_id in found and src_id != dst_id:
                        valid.append((src_id, dst_id, found[src_id]))
                    else:
                        skipped_missing_endpoints.append((src_id, dst_id))
                if valid:
                    await conn.executemany(
                        """
                        INSERT INTO knowledge.discovery_edges (
                            src_id, dst_id, edge_type, response_type, weight, created_by
                        ) VALUES ($1, $2, 'supersedes', 'supersedes', 1.0, $3)
                        ON CONFLICT (src_id, dst_id, edge_type) DO NOTHING
                        """,
                        valid,
                    )
                    applied = len(valid)

            sql_rows_after = await conn.fetch(
                """
                SELECT src_id, dst_id
                FROM knowledge.discovery_edges
                WHERE edge_type = 'supersedes'
                """
            )
            sql_pairs = {
                (r["src_id"], r["dst_id"])
                for r in sql_rows_after
                if r["src_id"] and r["dst_id"]
            }
            age_only = sorted(age_pairs - sql_pairs)
            sql_only = sorted(sql_pairs - age_pairs)

        union_pairs = age_pairs | sql_pairs
        non_superseded_targets, unresolved_superseded_ids = await supersession_gaps(
            conn, union_pairs
        )

        return {
            "apply": apply,
            "has_age": has_age,
            "age_supersedes_count": len(age_pairs),
            "sql_supersedes_count": len(sql_pairs),
            "applied": applied,
            "skipped_missing_endpoints": [
                {"src_id": s, "dst_id": d} for s, d in skipped_missing_endpoints
            ],
            "age_only_count": len(age_only),
            "age_only_pairs": [{"src_id": s, "dst_id": d} for s, d in age_only],
            "sql_only_count": len(sql_only),
            "sql_only_pairs": [{"src_id": s, "dst_id": d} for s, d in sql_only],
            "non_superseded_targets": non_superseded_targets,
            "unresolved_superseded_count": len(unresolved_superseded_ids),
            "unresolved_superseded_ids": unresolved_superseded_ids,
        }
    finally:
        await conn.close()


def main(argv: List[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--db-url",
        default=os.getenv("DB_POSTGRES_URL", DEFAULT_DB_URL),
        help="PostgreSQL DSN (defaults to DB_POSTGRES_URL or localhost governance).",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Backfill missing AGE SUPERSEDES pairs into knowledge.discovery_edges.",
    )
    parser.add_argument(
        "--graph",
        default=os.getenv("DB_AGE_GRAPH", DEFAULT_AGE_GRAPH),
        help="AGE graph name (defaults to DB_AGE_GRAPH or governance_graph).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Print structured JSON output.",
    )
    args = parser.parse_args(argv)

    report = asyncio.run(
        reconcile_supersedes(args.db_url, apply=args.apply, graph_name=args.graph)
    )
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print(
            f"AGE edges={report['age_supersedes_count']} "
            f"SQL edges={report['sql_supersedes_count']} "
            f"age_only={report['age_only_count']} "
            f"sql_only={report['sql_only_count']} "
            f"applied={report['applied']}"
        )
        print(
            f"Older targets not status='superseded' (preserved): "
            f"{len(report['non_superseded_targets'])}"
        )
        for item in report["non_superseded_targets"]:
            print(f"  - {item['discovery_id']} (status={item['status']})")
        print(
            f"status='superseded' without replacement edge/reply: "
            f"{report['unresolved_superseded_count']}"
        )
        for did in report["unresolved_superseded_ids"]:
            print(f"  - {did}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
