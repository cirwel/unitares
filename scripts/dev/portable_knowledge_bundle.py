#!/usr/bin/env python3
"""Create and verify a neutral, offline shared-memory portability bundle.

This is deliberately not an MCP import surface. It proves that full discovery
records can leave UNITARES in a versioned, hash-verified format and run through
a small independent SQLite substitute. Production database extraction and
restore remain separate, operator-controlled steps.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
from typing import Any, Sequence

_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from src.portable_bundle import (  # noqa: E402
    BUNDLE_SCHEMA,
    BUNDLE_VERSION,
    MANIFEST_FILENAME,
    RECORDS_FILENAME,
    BundleValidationError,
    canonical_json as _canonical_json,
    create_bundle,
    validate_bundle,
)

__all__ = [
    "BUNDLE_SCHEMA",
    "BUNDLE_VERSION",
    "MANIFEST_FILENAME",
    "RECORDS_FILENAME",
    "BundleValidationError",
    "create_bundle",
    "validate_bundle",
    "restore_sqlite",
    "search_sqlite",
    "main",
]

_TOKEN_RE = re.compile(r"[a-z0-9]+")


def restore_sqlite(bundle_dir: str | Path, database_path: str | Path) -> dict[str, int]:
    """Exactly and idempotently restore a bundle into a private substitute store.

    Restore means replacement, not merge: records absent from the validated
    bundle must not survive from an older restore.  The database is a portable
    offline artifact and is always restricted to the current user.
    """
    _, records = validate_bundle(bundle_dir)
    database = Path(database_path)
    parent_existed = database.parent.exists()
    database.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if not parent_existed:
        os.chmod(database.parent, 0o700)
    if not database.exists():
        descriptor = os.open(database, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        os.close(descriptor)
    os.chmod(database, 0o600)
    with sqlite3.connect(database) as connection:
        connection.execute("PRAGMA journal_mode=DELETE")
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS shared_memory (
                id TEXT PRIMARY KEY,
                agent_id TEXT NOT NULL,
                discovery_type TEXT NOT NULL,
                summary TEXT NOT NULL,
                details TEXT NOT NULL,
                document_json TEXT NOT NULL
            )
            """
        )
        connection.execute("DELETE FROM shared_memory")
        for record in records:
            connection.execute(
                """
                INSERT INTO shared_memory (
                    id, agent_id, discovery_type, summary, details, document_json
                ) VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    agent_id = excluded.agent_id,
                    discovery_type = excluded.discovery_type,
                    summary = excluded.summary,
                    details = excluded.details,
                    document_json = excluded.document_json
                """,
                (
                    str(record["id"]),
                    str(record["agent_id"]),
                    str(record["type"]),
                    str(record["summary"]),
                    str(record.get("details", "")),
                    _canonical_json(record),
                ),
            )
        restored = connection.execute("SELECT count(*) FROM shared_memory").fetchone()[0]
    os.chmod(database, 0o600)
    return {"bundle_records": len(records), "store_records": int(restored)}


def search_sqlite(
    database_path: str | Path,
    query: str,
    *,
    limit: int = 10,
) -> list[dict[str, Any]]:
    """Run deterministic lexical retrieval against the substitute store."""
    terms = _TOKEN_RE.findall(query.lower())
    if not terms or limit <= 0:
        return []
    with sqlite3.connect(database_path) as connection:
        rows = connection.execute(
            "SELECT id, summary, details, document_json FROM shared_memory"
        ).fetchall()

    ranked: list[tuple[int, str, dict[str, Any]]] = []
    for discovery_id, summary, details, document_json in rows:
        haystack = f"{summary} {details}".lower()
        score = sum(haystack.count(term) for term in terms)
        if score:
            ranked.append((score, str(discovery_id), json.loads(document_json)))
    ranked.sort(key=lambda item: (-item[0], item[1]))
    return [record for _, _, record in ranked[:limit]]


def _load_input(path: Path) -> Sequence[dict[str, Any]]:
    text = path.read_text(encoding="utf-8")
    if path.suffix == ".jsonl":
        return [json.loads(line) for line in text.splitlines() if line.strip()]
    value = json.loads(text)
    if isinstance(value, dict) and isinstance(value.get("discoveries"), list):
        return value["discoveries"]
    if not isinstance(value, list):
        raise BundleValidationError("input must be a JSON array, JSONL, or {discoveries: [...]}")
    return value


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)

    create = subparsers.add_parser("create")
    create.add_argument("--input", required=True, type=Path)
    create.add_argument("--output", required=True, type=Path)

    validate = subparsers.add_parser("validate")
    validate.add_argument("--bundle", required=True, type=Path)

    restore = subparsers.add_parser("restore-sqlite")
    restore.add_argument("--bundle", required=True, type=Path)
    restore.add_argument("--database", required=True, type=Path)

    search = subparsers.add_parser("search-sqlite")
    search.add_argument("--database", required=True, type=Path)
    search.add_argument("--query", required=True)
    search.add_argument("--limit", type=int, default=10)

    args = parser.parse_args(argv)
    try:
        if args.command == "create":
            result: Any = create_bundle(_load_input(args.input), args.output)
        elif args.command == "validate":
            manifest, records = validate_bundle(args.bundle)
            result = {"valid": True, "manifest": manifest, "records": len(records)}
        elif args.command == "restore-sqlite":
            result = restore_sqlite(args.bundle, args.database)
        else:
            result = search_sqlite(args.database, args.query, limit=args.limit)
    except (BundleValidationError, OSError, sqlite3.Error, json.JSONDecodeError) as exc:
        parser.error(str(exc))
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
