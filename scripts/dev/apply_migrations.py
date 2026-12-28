#!/usr/bin/env python3
"""Apply pending UNITARES Postgres migrations.

Runs the numbered SQL files in ``db/postgres/migrations/`` whose version is on
disk but not yet recorded in ``core.schema_migrations``, in version order,
through ``psql`` — exactly as a human would by hand (``psql -f``), into the same
table. It is a governed *executor* for the existing migration convention, **not
a new migration layer**: it owns no version table of its own and changes no
apply semantics. Drift *detection* stays owned by ``unitares_doctor.py``; this
tool imports the doctor's source/registry parsers so the two never diverge.

Safety posture (DDL on the governance DB is a deliberate, approved action):

* **Dry-run by default.** Without ``--apply`` it only reports what *would* run.
  The explicit ``--apply`` flag is the operator's approval of the DDL.
* **Refuses on registry drift.** A recorded migration whose name disagrees with
  its source file (``mismatch``), or a DB version with no source file
  (``unexpected`` — you are on a stale checkout), blocks ``--apply`` until the
  checkout/DB are reconciled.
* **Per-file verification.** After each file it confirms the
  ``core.schema_migrations`` row landed before continuing; it aborts (leaving
  later files unapplied) on the first failure.
* **Idempotent by construction.** Migration files self-register with
  ``ON CONFLICT (version) DO NOTHING`` and use ``IF NOT EXISTS`` DDL, and this
  tool only runs files whose version is absent from the registry — so a re-run
  is a no-op.

Usage::

    python3 scripts/dev/apply_migrations.py             # dry run (report only)
    python3 scripts/dev/apply_migrations.py --apply      # apply pending migrations
    python3 scripts/dev/apply_migrations.py --apply \
      --dialectic-writers-quiesced                       # required for 077/078
    python3 scripts/dev/apply_migrations.py --db-url postgresql://...

Exit status is non-zero on refusal (drift / missing file) or on any
apply/verify failure.
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
from pathlib import Path

# scripts/dev is on sys.path[0] when this runs as a script; import the doctor's
# single-sourced parsers so detection logic never forks from the CI gate.
from unitares_doctor import (
    DEFAULT_DB_URL,
    KNOWN_SCHEMA_MIGRATION_EXCEPTIONS,
    _checksum_drift,
    _file_checksum,
    _parse_schema_migration_rows,
    _query_applied_checksums,
    _redact,
    _source_schema_migrations,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
MIGRATIONS_DIR = REPO_ROOT / "db" / "postgres" / "migrations"
QUIESCENCE_REQUIRED_MIGRATIONS = frozenset({77, 78})
_DIALECTIC_INFLIGHT_STATES = (
    "reserved",
    "paused_agent_applied",
    "both_agents_applied",
    "reverting",
)


def compute_plan(
    expected: dict[int, str],
    actual: dict[int, str],
    exceptions: dict[int, str] | None = None,
) -> tuple[list[int], list[int], list[int]]:
    """Return (pending, mismatches, unexpected) version lists.

    * ``pending`` — versions defined by source files but not yet in the DB.
    * ``mismatches`` — versions in both whose recorded name != source name.
    * ``unexpected`` — versions in the DB with no source file (excluding the
      doctor's accepted history), i.e. the checkout is behind the deployed DB.
    """
    accepted = {**(exceptions or {}), **expected}
    pending = sorted(v for v in expected if v not in actual)
    mismatches = sorted(v for v in expected if v in actual and actual[v] != expected[v])
    unexpected = sorted(v for v in actual if v not in accepted)
    return pending, mismatches, unexpected


def query_applied(db_url: str) -> dict[int, str]:
    """Return {version: name} currently recorded in core.schema_migrations."""
    proc = subprocess.run(
        ["psql", db_url, "-X", "-Atqc",
         "SELECT version || '|' || name FROM core.schema_migrations ORDER BY version"],
        capture_output=True, text=True, timeout=10,
    )
    if proc.returncode != 0:
        raise SystemExit(
            f"error: core.schema_migrations not queryable at {_redact(db_url)}\n"
            f"{proc.stderr.strip()}"
        )
    return _parse_schema_migration_rows(proc.stdout)


def query_dialectic_inflight_count(db_url: str) -> int:
    """Count unresolved legacy terminal sagas before generation fencing lands.

    Migration 078 can assign a meaningful claim generation only to *future*
    sagas. A row already in one of the in-flight states would be backfilled to
    generation zero; later-state rows are intentionally not reclaimed by the
    reserved-saga reaper, so allowing one through can wedge its session
    permanently. Writer quiescence prevents new rows but does not prove the
    existing table is drained, hence this separate durable-state preflight.
    """
    states = ", ".join(_sql_literal(state) for state in _DIALECTIC_INFLIGHT_STATES)
    proc = subprocess.run(
        [
            "psql",
            db_url,
            "-X",
            "-Atqc",
            "SELECT count(*) FROM coordination.session_resolution_sagas "
            f"WHERE state IN ({states})",
        ],
        capture_output=True,
        text=True,
        timeout=10,
    )
    if proc.returncode != 0:
        raise SystemExit(
            "error: could not verify that dialectic resolution sagas are "
            f"drained at {_redact(db_url)}\n{proc.stderr.strip()}"
        )
    try:
        return int(proc.stdout.strip())
    except ValueError as exc:
        raise SystemExit(
            "error: unexpected in-flight saga count from PostgreSQL: "
            f"{proc.stdout.strip()!r}"
        ) from exc


def file_for_version(version: int) -> Path | None:
    """Return the migration file for a version, or None if absent."""
    matches = sorted(MIGRATIONS_DIR.glob(f"{version:03d}_*.sql"))
    return matches[0] if matches else None


def graph_search_path(db_url: str) -> str | None:
    """The session search path with ``ag_catalog`` added, where that schema exists.

    Apache AGE keeps the operators for its graph ids there. A migration that
    joins graph tables fails without it (089 did: ``operator does not exist:
    ag_catalog.graphid = ag_catalog.graphid``), and passes on a test database
    that has no graph. None when the database has no ``ag_catalog``, when the
    path already names it, or when the path cannot be read.
    """
    proc = subprocess.run(
        ["psql", db_url, "-X", "-Atqc",
         "SELECT current_setting('search_path') WHERE to_regnamespace('ag_catalog') IS NOT NULL"],
        capture_output=True, text=True, timeout=10,
    )
    current = proc.stdout.strip()
    if proc.returncode != 0 or not current:
        return None
    names = [name.strip() for name in current.split(",")]
    # A name that would need quoting inside PGOPTIONS is not worth guessing at.
    if "ag_catalog" in names or not all(re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*|"\$user"', n) for n in names):
        return None
    return ",".join([*names, "ag_catalog"])


def apply_file(db_url: str, path: Path) -> bool:
    """Run one migration file through psql, stopping on the first SQL error.

    Uses plain ``psql -f`` (no wrapping transaction) to match the documented
    manual path exactly — some migrations (e.g. CREATE INDEX CONCURRENTLY)
    cannot run inside a single transaction. Resolve psql's repo-relative
    includes from this checkout, independent of the caller's working directory,
    and disable startup files so they cannot redirect or inject migration SQL.
    """
    env = None
    search_path = graph_search_path(db_url)
    if search_path:
        # Last on the path, so nothing in it shadows a name the file meant.
        options = f"{os.environ.get('PGOPTIONS', '')} -c search_path={search_path}".strip()
        env = {**os.environ, "PGOPTIONS": options}
    proc = subprocess.run(
        ["psql", db_url, "-X", "-v", "ON_ERROR_STOP=1", "-q", "-f", str(path.resolve())],
        capture_output=True, text=True, cwd=REPO_ROOT, env=env,
    )
    if proc.stdout.strip():
        print(proc.stdout.strip())
    if proc.returncode != 0:
        print(f"  FAILED: {path.name}\n{proc.stderr.strip()}", file=sys.stderr)
        return False
    return True


def record_checksum(db_url: str, version: int, path: Path) -> bool:
    """Write the applied file's sha256 into core.schema_migrations.

    Runs after the file itself, because a file cannot contain its own hash. Only
    fills a NULL — an existing checksum is never overwritten, so this can never
    launder a mismatch into agreement. A database still on pre-062 schema has no
    checksum column; that is reported, not treated as failure, so this tool
    keeps working against an older deployment.
    """
    proc = subprocess.run(
        ["psql", db_url, "-X", "-v", "ON_ERROR_STOP=1", "-Atqc",
         "UPDATE core.schema_migrations SET checksum = %s "
         "WHERE version = %d AND checksum IS NULL" % (_sql_literal(_file_checksum(path)), version)],
        capture_output=True, text=True, timeout=10,
    )
    if proc.returncode != 0:
        stderr = proc.stderr.strip()
        if "checksum" in stderr and "does not exist" in stderr:
            print("  note: checksum column absent (DB predates migration 062) "
                  "— content anchoring not recorded for this apply")
            return True
        print(f"  WARNING: could not record checksum for version {version}: {stderr}",
              file=sys.stderr)
        return False
    return True


def _sql_literal(value: str) -> str:
    """Quote a string for inline SQL. Values here are hex digests, but the
    escaping is unconditional so this stays safe if the caller ever changes."""
    return "'" + value.replace("'", "''") + "'"


def checksum_refusals(db_url: str) -> list[str]:
    """Registered checksums that disagree with the file now on disk.

    This is the refusal that did not exist for 034: a version already in the
    registry was never re-read, so a file edited after its apply stayed
    invisible forever. Blocking here means the next apply surfaces it instead of
    silently building on a schema nobody can describe.
    """
    recorded = _query_applied_checksums(db_url)
    if not recorded:
        return []
    mismatches, _unverifiable = _checksum_drift(recorded, MIGRATIONS_DIR)
    return mismatches


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Apply pending UNITARES Postgres migrations (dry-run by default).",
    )
    parser.add_argument(
        "--apply", action="store_true",
        help="actually apply pending migrations (default: report only)",
    )
    parser.add_argument(
        "--dialectic-writers-quiesced",
        action="store_true",
        help="attest that dialectic traffic is blocked and both old Python and "
             "BEAM writer/liveness runtimes are stopped; required before "
             "applying migration 077 or 078",
    )
    parser.add_argument(
        "--check", action="store_true",
        help="preflight gate: exit non-zero if the DB is not fully in sync with "
             "the source manifest (any pending migration or drift). Unlike the "
             "default dry-run — which exits 0 when migrations are merely pending "
             "— this is meant to gate a deploy from restarting code that expects "
             "an unapplied schema.",
    )
    parser.add_argument(
        "--print-db-version", action="store_true",
        help="print only the highest applied schema version (0 if empty); "
             "read-only deploy compatibility probe",
    )
    parser.add_argument(
        "--db-url", default=DEFAULT_DB_URL,
        help=f"Postgres DSN (default: {_redact(DEFAULT_DB_URL)})",
    )
    args = parser.parse_args(argv)

    actual = query_applied(args.db_url)
    if args.print_db_version:
        print(max(actual) if actual else 0)
        return 0
    expected = _source_schema_migrations(REPO_ROOT)
    pending, mismatches, unexpected = compute_plan(
        expected, actual, KNOWN_SCHEMA_MIGRATION_EXCEPTIONS
    )

    db_version = max(actual) if actual else None
    src_max = max(expected) if expected else None
    print(
        f"DB {_redact(args.db_url)} at version {db_version}; "
        f"source manifest defines {len(expected)} migration(s) (max {src_max})."
    )

    if mismatches:
        print("\nregistry mismatch (db name != source name):", file=sys.stderr)
        for v in mismatches:
            print(f"  {v}: db={actual[v]!r} source={expected[v]!r}", file=sys.stderr)
    if unexpected:
        print(
            "\nDB has versions with no source file (checkout behind the deployed DB?):",
            file=sys.stderr,
        )
        for v in unexpected:
            print(f"  {v}: {actual[v]!r}", file=sys.stderr)

    # Content drift: a registered version whose file has since changed. Distinct
    # from a name mismatch — the name can agree while the SQL does not.
    content_drift = checksum_refusals(args.db_url)
    if content_drift:
        print("\ncontent drift (file changed after it was applied):", file=sys.stderr)
        for issue in content_drift:
            print(f"  {issue}", file=sys.stderr)

    if args.check:
        # Preflight gate: the DB is "ready for this code" only when there is
        # nothing left to do. Any pending migration, name mismatch, or DB
        # version with no source file blocks — a deploy must not restart code
        # that expects an unapplied (or divergent) schema.
        blockers: list[str] = []
        if pending:
            blockers.append(f"{len(pending)} pending migration(s): {pending}")
        if mismatches:
            blockers.append(f"{len(mismatches)} name mismatch(es): {mismatches}")
        if unexpected:
            blockers.append(
                f"{len(unexpected)} DB version(s) with no source file "
                f"(checkout behind the deployed DB): {unexpected}"
            )
        if content_drift:
            blockers.append(
                f"{len(content_drift)} migration(s) whose file changed after "
                f"being applied (see above)"
            )
        if blockers:
            print("\nMigration check FAILED — DB not in sync with the source manifest:",
                  file=sys.stderr)
            for b in blockers:
                print(f"  - {b}", file=sys.stderr)
            print("\nApply with: python3 scripts/dev/apply_migrations.py --apply",
                  file=sys.stderr)
            return 1
        print("\nMigration check OK — DB in sync with the source manifest.")
        return 0

    if not pending:
        if mismatches or unexpected:
            print("\nNo pending migrations, but drift is present (see above).", file=sys.stderr)
            return 1
        print("\nNo pending migrations — registry matches the source manifest.")
        return 0

    print(f"\n{len(pending)} pending migration(s):")
    plan: list[tuple[int, Path]] = []
    missing_files: list[int] = []
    for v in pending:
        path = file_for_version(v)
        if path is None:
            missing_files.append(v)
            print(f"  {v}: {expected[v]!r}  -> NO FILE FOUND", file=sys.stderr)
            continue
        backfill = "  (back-fill: below current DB max)" if (
            db_version is not None and v < db_version
        ) else ""
        print(f"  {v}: {expected[v]!r}  [{path.name}]{backfill}")
        plan.append((v, path))

    if mismatches or unexpected or missing_files or content_drift:
        print(
            "\nRefusing to apply: reconcile the drift / missing-file issues above first.",
            file=sys.stderr,
        )
        return 1

    if not args.apply:
        print("\nDry run. Re-run with --apply to execute the plan above.")
        return 0

    quiescence_pending = sorted(
        QUIESCENCE_REQUIRED_MIGRATIONS.intersection(pending)
    )
    if quiescence_pending and not args.dialectic_writers_quiesced:
        print(
            "\nRefusing to apply migration(s) "
            f"{quiescence_pending}: they change the live dialectic writer "
            "contract. Block submissions, stop/drain both Python and BEAM "
            "writers and liveness sweepers, then use the coordinated "
            "lease-plane schema-only command (or pass "
            "--dialectic-writers-quiesced from that controlled window).",
            file=sys.stderr,
        )
        return 1

    print("\nApplying...")
    checked_dialectic_drain = False
    for v, path in plan:
        if v in QUIESCENCE_REQUIRED_MIGRATIONS and not checked_dialectic_drain:
            inflight = query_dialectic_inflight_count(args.db_url)
            if inflight:
                print(
                    "Refusing dialectic frontier migration: "
                    f"{inflight} resolution saga(s) remain in an in-flight "
                    "state. Reconcile or explicitly revert those generations "
                    "while both writers stay stopped, then retry.",
                    file=sys.stderr,
                )
                return 1
            checked_dialectic_drain = True
        print(f"-> {path.name}")
        if not apply_file(args.db_url, path):
            print(f"Aborted at version {v}; later migrations not applied.", file=sys.stderr)
            return 1
        recorded = query_applied(args.db_url)
        if v not in recorded:
            print(
                f"  applied but version {v} is not recorded in schema_migrations — abort.",
                file=sys.stderr,
            )
            return 1
        if not record_checksum(args.db_url, v, path):
            print(
                f"  applied and registered, but the content anchor for version {v} "
                f"could not be written — abort rather than leave a row that "
                f"future runs will read as unverifiable.",
                file=sys.stderr,
            )
            return 1
        print(f"  ok: version {v} recorded ({recorded[v]!r})")

    print(f"\nApplied {len(plan)} migration(s); DB now at version {max(query_applied(args.db_url))}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
