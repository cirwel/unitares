"""Durable record of the fingerprints the observer has already written.

The server keeps a 30-minute in-memory dedup window that a restart clears, so
it cannot be what stops a 5-minute poll from writing each fact again. The
observer keeps its own set, in one SQLite file, and checks it before writing.

With ``--record-outcomes`` the same file also holds the outcome queue
(``pending_outcomes``): graded outcomes waiting on their event's answer or on
their own delivery. See ``outcomes.py``.

Stage 2 (``github.claim_checked``) stores currently-open contradicted claims in
``open_claims`` so closure via a later agent check-in, PR-body edit, or passing
CI run survives observer restarts and ``/v1/timeline`` lookback rotation.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


class FingerprintStore:
    """Fingerprints already emitted, surviving an observer restart."""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(self.path)
        self._db.execute(
            "CREATE TABLE IF NOT EXISTS emitted ("
            "fingerprint TEXT PRIMARY KEY, event_type TEXT NOT NULL, recorded_at TEXT NOT NULL)"
        )
        self._db.execute(
            "CREATE TABLE IF NOT EXISTS pending_outcomes ("
            "key TEXT PRIMARY KEY, payload TEXT NOT NULL, accepted INTEGER NOT NULL, "
            "created_at TEXT NOT NULL)"
        )
        self._db.execute(
            "CREATE TABLE IF NOT EXISTS open_claims ("
            "claim_key TEXT PRIMARY KEY, repo_id TEXT NOT NULL, pr INTEGER NOT NULL, "
            "checkin_state_id INTEGER NOT NULL, payload TEXT NOT NULL, created_at TEXT NOT NULL)"
        )
        self._db.execute(
            "CREATE TABLE IF NOT EXISTS settled_claims ("
            "claim_key TEXT PRIMARY KEY, recorded_at TEXT NOT NULL)"
        )
        self._db.commit()

    def has(self, fingerprint: str) -> bool:
        row = self._db.execute(
            "SELECT 1 FROM emitted WHERE fingerprint = ?", (fingerprint,)
        ).fetchone()
        return row is not None

    def add(self, fingerprint: str, event_type: str) -> bool:
        """Record a fingerprint. False when it was already there."""
        cursor = self._db.execute(
            "INSERT OR IGNORE INTO emitted (fingerprint, event_type, recorded_at) VALUES (?, ?, ?)",
            (fingerprint, event_type, datetime.now(timezone.utc).isoformat()),
        )
        self._db.commit()
        return cursor.rowcount == 1

    def pending_state(self, key: str) -> str | None:
        """``queued``, ``accepted`` or None for an outcome key."""
        row = self._db.execute(
            "SELECT accepted FROM pending_outcomes WHERE key = ?", (key,)
        ).fetchone()
        if row is None:
            return None
        return "accepted" if row[0] else "queued"

    def put_pending(self, key: str, payload: dict, *, accepted: bool) -> None:
        """Queue an outcome, or replace the queued one."""
        self._db.execute(
            "INSERT INTO pending_outcomes (key, payload, accepted, created_at) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(key) DO UPDATE SET payload = excluded.payload, accepted = excluded.accepted",
            (key, json.dumps(payload, sort_keys=True), int(accepted), datetime.now(timezone.utc).isoformat()),
        )
        self._db.commit()

    def pending_payload(self, key: str) -> dict | None:
        row = self._db.execute(
            "SELECT payload FROM pending_outcomes WHERE key = ?", (key,)
        ).fetchone()
        return None if row is None else json.loads(row[0])

    def accept_pending(self, key: str) -> None:
        self._db.execute("UPDATE pending_outcomes SET accepted = 1 WHERE key = ?", (key,))
        self._db.commit()

    def drop_pending(self, key: str) -> None:
        self._db.execute("DELETE FROM pending_outcomes WHERE key = ?", (key,))
        self._db.commit()

    def accepted_pending(self) -> list[tuple[str, dict]]:
        rows = self._db.execute(
            "SELECT key, payload FROM pending_outcomes WHERE accepted = 1 ORDER BY key"
        ).fetchall()
        return [(key, json.loads(payload)) for key, payload in rows]

    def open_claims_for_pr(self, repo_id: str, pr: int) -> dict[int, dict[str, Any]]:
        rows = self._db.execute(
            "SELECT checkin_state_id, payload FROM open_claims "
            "WHERE repo_id = ? AND pr = ? ORDER BY checkin_state_id",
            (str(repo_id), int(pr)),
        ).fetchall()
        return {int(state_id): json.loads(payload) for state_id, payload in rows}

    def put_open_claim(
        self,
        claim_key: str,
        repo_id: str,
        pr: int,
        checkin_state_id: int,
        payload: dict[str, Any],
    ) -> None:
        self._db.execute(
            "INSERT INTO open_claims (claim_key, repo_id, pr, checkin_state_id, payload, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(claim_key) DO UPDATE SET payload = excluded.payload",
            (
                claim_key,
                str(repo_id),
                int(pr),
                int(checkin_state_id),
                json.dumps(payload, sort_keys=True),
                datetime.now(timezone.utc).isoformat(),
            ),
        )
        self._db.commit()

    def drop_open_claim(self, claim_key: str) -> None:
        self._db.execute("DELETE FROM open_claims WHERE claim_key = ?", (claim_key,))
        self._db.commit()

    def has_settled_claim(self, claim_key: str) -> bool:
        row = self._db.execute(
            "SELECT 1 FROM settled_claims WHERE claim_key = ?", (claim_key,)
        ).fetchone()
        return row is not None

    def put_settled_claim(self, claim_key: str) -> None:
        self._db.execute(
            "INSERT OR IGNORE INTO settled_claims (claim_key, recorded_at) VALUES (?, ?)",
            (claim_key, datetime.now(timezone.utc).isoformat()),
        )
        self._db.commit()

    def count(self) -> int:
        return int(self._db.execute("SELECT COUNT(*) FROM emitted").fetchone()[0])

    def close(self) -> None:
        self._db.close()


def read_only_fingerprints(path: str | Path) -> frozenset[str]:
    """The fingerprints in an existing store, without creating or changing it.

    Raises ``sqlite3.Error`` when the file is not a fingerprint store.
    """
    path = Path(path)
    if not path.exists():
        return frozenset()
    # ``as_uri`` escapes ``?``, ``#`` and ``%`` in the path.
    db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        return frozenset(row[0] for row in db.execute("SELECT fingerprint FROM emitted"))
    finally:
        db.close()


def read_only_pending(path: str | Path) -> list[tuple[str, dict, bool]]:
    """The queued outcomes in an existing store, without creating or changing it.

    ``(key, payload, accepted)`` rows; none for a missing file or a store made
    before the outcome queue existed. Raises ``sqlite3.Error`` when the file is
    not a fingerprint store.
    """
    path = Path(path)
    if not path.exists():
        return []
    db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        has_table = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'pending_outcomes'"
        ).fetchone()
        if has_table is None:
            return []
        rows = db.execute(
            "SELECT key, payload, accepted FROM pending_outcomes ORDER BY key"
        ).fetchall()
        return [(key, json.loads(payload), bool(accepted)) for key, payload, accepted in rows]
    finally:
        db.close()


def read_only_open_claims(path: str | Path) -> dict[tuple[str, int], dict[int, dict[str, Any]]]:
    """Currently-open ``claim_checked`` records in an existing store, read-only.

    Returns ``{(repo_id, pr): {checkin_state_id: payload}}``; empty for a
    missing file or a store created before Stage 2 added ``open_claims``.
    Raises ``sqlite3.Error`` when the file is not a SQLite store.
    """
    path = Path(path)
    if not path.exists():
        return {}
    db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        has_table = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'open_claims'"
        ).fetchone()
        if has_table is None:
            return {}
        rows = db.execute(
            "SELECT repo_id, pr, checkin_state_id, payload FROM open_claims "
            "ORDER BY repo_id, pr, checkin_state_id"
        ).fetchall()
        grouped: dict[tuple[str, int], dict[int, dict[str, Any]]] = {}
        for repo_id, pr, state_id, payload in rows:
            grouped.setdefault((str(repo_id), int(pr)), {})[int(state_id)] = json.loads(payload)
        return grouped
    finally:
        db.close()


def read_only_settled_claims(path: str | Path) -> frozenset[str]:
    """Settled agreeing claim keys in an existing store, read-only."""
    path = Path(path)
    if not path.exists():
        return frozenset()
    db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        has_table = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'settled_claims'"
        ).fetchone()
        if has_table is None:
            return frozenset()
        return frozenset(row[0] for row in db.execute("SELECT claim_key FROM settled_claims"))
    finally:
        db.close()
