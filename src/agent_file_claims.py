"""Claims an agent makes on the files it is working on.

A claim tells other agents that a change is in progress. It blocks no edit and
is not the per-edit lease the plugin takes (``src/lease_plane/file_claims.py``).
Design: docs/proposals/active/agent-file-claims-v0.md.
"""

from __future__ import annotations

import hashlib
import ntpath
import posixpath
from typing import Any, Iterable, Sequence

MAX_PATHS = 50
# A longer value would not fit an entry of the unique index.
MAX_PATH_BYTES = 2000
MAX_LISTED = 200
MAX_RELATED = 3

_OPEN = """
    c.path, c.holder_id, a.label AS holder_name, c.session_hash, c.reason, c.work,
    c.claimed_at, c.expires_at
    FROM core.file_claims c LEFT JOIN core.agents a ON a.id = c.holder_id
    WHERE c.released_at IS NULL
"""


def normalize_path(value: Any) -> str:
    """Compare paths as text: this server may not be able to see the files."""
    if not isinstance(value, str) or not value.strip():
        raise ValueError("each path must be a non-empty string")
    if any(ord(char) < 32 or ord(char) == 127 for char in value):
        raise ValueError("a path must not contain control characters")
    if value.startswith("/"):
        # normpath keeps exactly two leading slashes; one file, one name.
        path = "/" + posixpath.normpath(value).lstrip("/")
        is_folder = value.endswith("/") or path == "/"
    elif ntpath.splitdrive(value)[0] and ntpath.isabs(value):
        # Windows ignores case and accepts either slash.
        path = ntpath.normcase(ntpath.normpath(value))
        is_folder = value.endswith(("/", "\\")) or path.endswith("\\")
    else:
        raise ValueError(f"not an absolute path: {value[:200]!r}")
    if is_folder:
        raise ValueError(f"claims are for files, not folders: {value[:200]!r}")
    try:
        size = len(path.encode("utf-8"))
    except UnicodeEncodeError as exc:
        raise ValueError("a path must be valid text") from exc
    if size > MAX_PATH_BYTES:
        raise ValueError(f"a path may be at most {MAX_PATH_BYTES} bytes")
    return path


def normalize_paths(values: Any) -> list[str]:
    if not isinstance(values, (list, tuple)) or not values:
        raise ValueError("paths must be a list with at least one absolute path")
    if len(values) > MAX_PATHS:
        raise ValueError(f"at most {MAX_PATHS} paths per call")
    return sorted({normalize_path(value) for value in values})


def session_hash(client_session_id: str | None) -> str | None:
    if not client_session_id:
        return None
    return hashlib.sha256(client_session_id.encode("utf-8")).hexdigest()


async def _lock(conn: Any, paths: Iterable[str], work: str | None = None) -> Any:
    """Serialize writers of the same paths; return the time once locked.

    One statement per lock keeps the order certain. ``now()`` would give the
    start of the transaction, which is before any wait for these locks.
    """
    await conn.execute("SET LOCAL lock_timeout = '3s'")
    # Include the label in the same ordered lock set so simultaneous claims
    # in separate checkouts cannot both miss each other. It has no owner.
    names = ["file_claim:" + path for path in paths]
    if work:
        names.append("file_claim_work:" + work)
    keys = await conn.fetch(
        "SELECT DISTINCT hashtextextended(p, 0) AS key FROM unnest($1::text[]) p ORDER BY key",
        names,
    )
    for row in keys:
        await conn.execute("SELECT pg_advisory_xact_lock($1)", row["key"])
    return await conn.fetchval("SELECT clock_timestamp()")


async def claim(
    conn: Any, *, paths: Sequence[str], holder: str, session: str | None, reason: str,
    work: str | None, ttl_minutes: int, override: bool,
) -> dict[str, Any]:
    """Claim every path, or none of them. ``paths`` come from normalize_paths."""
    async with conn.transaction():
        now = await _lock(conn, paths, work)
        await conn.execute(
            """UPDATE core.file_claims SET released_at = $2, release_reason = 'expired'
               WHERE path = ANY($1::text[]) AND released_at IS NULL AND expires_at <= $2""",
            list(paths), now,
        )
        others = await conn.fetch(
            f"SELECT {_OPEN} AND c.path = ANY($1::text[]) AND c.holder_id <> $2 ORDER BY c.path",
            list(paths), holder,
        )
        if others and not override:
            return {"claimed": False, "conflicts": [dict(row) for row in others]}
        if others:
            await conn.execute(
                """UPDATE core.file_claims
                   SET released_at = $3, release_reason = 'overridden', overridden_by = $2
                   WHERE path = ANY($1::text[]) AND released_at IS NULL AND holder_id <> $2""",
                list(paths), holder, now,
            )
        rows = await conn.fetch(
            """INSERT INTO core.file_claims
                 (path, holder_id, session_hash, reason, work, claimed_at, expires_at)
               SELECT p, $2, $3, $4, $5, $6::timestamptz,
                      $6::timestamptz + make_interval(mins => $7::int)
               FROM unnest($1::text[]) p
               ON CONFLICT (path) WHERE released_at IS NULL DO UPDATE
                 SET session_hash = EXCLUDED.session_hash, reason = EXCLUDED.reason,
                     work = EXCLUDED.work, expires_at = EXCLUDED.expires_at
                 WHERE core.file_claims.holder_id = EXCLUDED.holder_id
               RETURNING path, expires_at""",
            list(paths), holder, session, reason, work, now, ttl_minutes,
        )
        if len(rows) != len(paths):
            # Unreachable while every writer takes _lock; roll back if one does not.
            raise RuntimeError("a file claim changed hands during the call")
        # One example per *other* agent. A matching label is only advice,
        # even if override was requested for an exact path.
        related = []
        if work:
            related = await conn.fetch(
                f"""SELECT * FROM (
                        SELECT DISTINCT ON (c.holder_id) {_OPEN}
                        AND c.expires_at > clock_timestamp() AND c.work = $1 AND c.holder_id <> $2
                        ORDER BY c.holder_id, c.claimed_at DESC, c.path
                    ) matches ORDER BY claimed_at DESC, path LIMIT $3""",
                work, holder, MAX_RELATED + 1,
            )
        return {
            "claimed": True,
            "related": [dict(row) for row in related[:MAX_RELATED]],
            "more_related": len(related) > MAX_RELATED,
            "expires_at": rows[0]["expires_at"],
            "overridden": [dict(row) for row in others],
        }


async def release(
    conn: Any, *, holder: str, paths: Sequence[str] | None, session: str | None,
) -> list[str]:
    """End the holder's claims on ``paths``, or, without paths, those of this session."""
    async with conn.transaction():
        if paths is None:
            rows = await conn.fetch(
                """SELECT path FROM core.file_claims
                   WHERE holder_id = $1 AND session_hash = $2 AND released_at IS NULL""",
                holder, session,
            )
            wanted = [row["path"] for row in rows]
        else:
            wanted = list(paths)
        now = await _lock(conn, wanted)
        # Checked again under the lock: a claim may have changed hands since.
        rows = await conn.fetch(
            """UPDATE core.file_claims SET released_at = $4, release_reason = 'released'
               WHERE path = ANY($1::text[]) AND holder_id = $2 AND released_at IS NULL
                 AND expires_at > $4 AND ($5 OR session_hash = $3)
               RETURNING path""",
            wanted, holder, session, now, paths is not None,
        )
    return sorted(row["path"] for row in rows)


async def active(
    conn: Any, *, paths: Sequence[str] | None = None, work: str | None = None,
) -> tuple[list[dict[str, Any]], bool]:
    """Active claims, newest first, and whether more exist than were returned."""
    rows = await conn.fetch(
        f"""SELECT {_OPEN} AND c.expires_at > clock_timestamp()
              AND ($1::text[] IS NULL OR c.path = ANY($1::text[]))
              AND ($2::text IS NULL OR c.work = $2)
            ORDER BY c.claimed_at DESC, c.path LIMIT {MAX_LISTED + 1}""",
        list(paths) if paths is not None else None, work,
    )
    return [dict(row) for row in rows[:MAX_LISTED]], len(rows) > MAX_LISTED
