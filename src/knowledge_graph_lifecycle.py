"""
Knowledge Graph Data Lifecycle Management

PHILOSOPHY (2025-12-26):
Never delete memories. Archive forever. Forced amnesia is not governance.

LIFECYCLE TIERS:
- Tier 1: Permanent (never auto-archive)
    - type: architectural_decision, learning, pattern (plus the backend-only
      root_cause_analysis, migration — see PERMANENT_TYPES)
    - tags: ["permanent", "foundational", "architecture", "decision"]
    - permanence governs RETENTION; deliberate supersession is gated on the
      TAGS only (KnowledgeGraphLifecycle.is_permanent_by_tag)

- Tier 2: Resolved → Archived (30 days after resolved)
    - Default for resolved items
    - Work items, bugs, tasks

- Tier 3: Conditional (archive when superseded)
    - Explicit supersession via superseded_by field
    - Old documentation when new version exists

- Ephemeral: Only if explicitly tagged
    - tags: ["ephemeral", "temp", "scratch"]
    - Archived after 7 days

Storage tiers:
- open/resolved: Hot (active queries)
- archived: Warm (recent history)
- cold: Cold (long-term memory, queryable with include_cold=true)
"""

import asyncio
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import logging
from typing import List, Dict, Any, Optional, Set, Tuple

logger = logging.getLogger(__name__)

# How many failed ids one warning or one summary entry names. The count beside
# them is always exact; the ids are a sample, so a sweep in which every update
# fails (the database gone mid-run) cannot put a thousand ids in one log line
# or one tool response.
FAILED_ID_SAMPLE_LIMIT = 20

# An exception's text can carry a whole query; the warning keeps the start.
_FAILURE_REASON_LIMIT = 200


@dataclass
class PassOutcome:
    """What one lifecycle pass did.

    ``changed`` holds the ids whose update the backend confirmed. In a dry run
    nothing is written, so it holds the ids the pass would change. ``failed``
    holds the ids whose update the backend refused (``update_discovery``
    returned a falsy value) or raised on; it is always empty in a dry run.
    ``skipped_permanent`` is counted by the resolved -> archived pass only.
    """

    changed: List[str] = field(default_factory=list)
    failed: List[str] = field(default_factory=list)
    skipped_permanent: int = 0


async def _apply_update(graph, discovery_id: str, updates: Dict[str, Any]) -> Optional[str]:
    """Apply one update through the backend. Return None, or why it failed.

    Both backends return False for an update they did not make: the Postgres
    backend when no row has the id, the AGE backend when its query fails (it
    logs the error and rolls back). The Postgres backend lets a database error
    raise, and so does the AGE backend's no-graph path. Either way that one
    row did not change, so the error is that row's failure and the rest of
    the pass still runs, as it already did on the AGE graph path.
    """
    try:
        ok = await graph.update_discovery(discovery_id, updates)
    except Exception as exc:  # noqa: BLE001 — one row's failure must not end the pass
        return f"{type(exc).__name__}: {exc}"[:_FAILURE_REASON_LIMIT]
    return None if ok else "the backend reported no update"


def _warn_failed_updates(
    action: str, failed: List[str], attempted: int, first_reason: Optional[str]
) -> None:
    """One warning per pass that had failures, naming a bounded sample of ids."""
    if not failed:
        return
    sample = failed[:FAILED_ID_SAMPLE_LIMIT]
    more = len(failed) - len(sample)
    logger.warning(
        "KG lifecycle: %d of %d %s failed and were left as they were; ids: %s%s; first reason: %s",
        len(failed),
        attempted,
        action,
        ", ".join(sample),
        f" (and {more} more)" if more else "",
        first_reason,
    )


def _failed_suffix(outcome: PassOutcome) -> str:
    return f" ({len(outcome.failed)} failed)" if outcome.failed else ""


def _failed_update_total(summary: Dict[str, Any]) -> int:
    """How many updates a cleanup summary reports as failed, across its passes."""
    failed = summary.get("failed_updates") or {}
    return sum(int(entry.get("count", 0)) for entry in failed.values())


# Best-effort in-process lifecycle health tracking for operator diagnostics.
_KG_LIFECYCLE_STATUS: Dict[str, Any] = {
    "status": "unknown",
    "last_run": None,
    "last_error": None,
}


def _record_kg_lifecycle_status(*, status: str, last_error: Optional[str] = None) -> None:
    """Record the most recent KG lifecycle outcome for health reporting."""
    _KG_LIFECYCLE_STATUS["status"] = status
    _KG_LIFECYCLE_STATUS["last_run"] = datetime.now().isoformat()
    _KG_LIFECYCLE_STATUS["last_error"] = last_error


def get_kg_lifecycle_health() -> Dict[str, Any]:
    """Return the latest KG lifecycle status for operator-facing health checks."""
    return dict(_KG_LIFECYCLE_STATUS)


# Lifecycle policy definitions
#
# ⛔ Every entry must be a value `DiscoveryType` can actually hold. This set was
# hand-written and drifted: it read "architecture_decision", which is not a
# storable type — the real one is "architectural_decision" — so for its whole
# life the "never auto-archive" protection covered none of them. Measured
# 2026-09-08 against the live KG: of 1,784 discoveries, `architecture_decision`
# matched 0, `root_cause_analysis` 0, and `migration` 0; only `learning` (16)
# and `pattern` (33) matched anything at all. Three of five entries were inert.
#
# Whether it has already cost anything is NOT established. 14 architectural
# decisions were archived in a single minute on 2026-06-27, none carrying a
# protective tag — but that batch is 100% one type, which looks more like a
# deliberate type-targeted sweep than an age-based archiver, and an age-based
# one would have hit mixed types. The archival path is not shown to have run
# that day. So: the protection was inert, which is the defect; the June batch
# is not offered as its consequence.
#
# The Literal beside it in src/mcp_handlers/schemas/knowledge.py carries the
# comment "Derived, not hand-listed, so it can't drift from the type"; this set
# is the counterexample. It stays hand-written because it is a policy choice
# rather than the full enumeration, so `test_permanent_types_are_storable`
# pins the membership instead.
PERMANENT_TYPES: Set[str] = {
    "architectural_decision",
    "learning",
    "pattern",
    # No MCP caller can write these two — both vocabularies reject them — but
    # `DiscoveryNode.type` is unconstrained and the column is plain TEXT, so a
    # direct backend caller still can. Review, 2026-09-08: a first draft
    # removed them as dead weight, and a dry run showed an old resolved
    # `root_cause_analysis` becoming an archive candidate as a result. Zero
    # rows here proves no current exposure, not impossibility. Keeping two
    # inert strings costs nothing; dropping a protection costs a category.
    "root_cause_analysis",
    "migration",
}

PERMANENT_TAGS: Set[str] = {
    "permanent",
    "foundational",
    "architecture",
    "decision",
}

EPHEMERAL_TAGS: Set[str] = {
    "ephemeral",
    "temp",
    "scratch",
    "test",
    "demo",
}


def _parse_iso_dt(value: Optional[str]) -> Optional[datetime]:
    """Parse an ISO-8601 timestamp string, returning None if missing or malformed."""
    if not value or not isinstance(value, str):
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        return None


def _is_older_than(ts_value: Optional[str], cutoff: datetime) -> bool:
    """Compare an ISO timestamp string against ``cutoff`` across naive/aware forms."""
    if not ts_value:
        return False
    parsed = _parse_iso_dt(ts_value)
    if parsed is None:
        return ts_value < cutoff.isoformat()
    if parsed.tzinfo is not None and cutoff.tzinfo is None:
        return parsed < cutoff.astimezone(parsed.tzinfo)
    if parsed.tzinfo is None and cutoff.tzinfo is not None:
        return parsed < cutoff.replace(tzinfo=None)
    return parsed < cutoff


class KnowledgeGraphLifecycle:
    """Manages knowledge graph data lifecycle - NEVER DELETES"""

    QUERY_PAGE_LIMIT: int = 1000
    MAX_QUERY_PAGES: int = 5

    def __init__(self, graph=None):
        """
        Initialize lifecycle manager.

        Args:
            graph: Knowledge graph backend instance (optional, lazy-loaded)
        """
        self._graph = graph

        # Lifecycle thresholds (days)
        self.RESOLVED_TO_ARCHIVED_DAYS = 30   # Archive resolved after 30 days
        self.ARCHIVED_TO_COLD_DAYS = 90       # Move to cold after 90 days total
        self.EPHEMERAL_ARCHIVE_DAYS = 7       # Archive ephemeral after 7 days
        # NO DELETION - memories persist forever

    async def _get_graph(self):
        """Get knowledge graph instance (lazy initialization)."""
        if self._graph is None:
            from src.knowledge_graph import get_knowledge_graph
            self._graph = await get_knowledge_graph()
        return self._graph

    async def _query_status_candidates(self, graph, status: str) -> List[Any]:
        """Fetch up to ``MAX_QUERY_PAGES * QUERY_PAGE_LIMIT`` (5,000) rows per status bucket.

        ``graph.query`` orders newest first (`ORDER BY created_at DESC LIMIT N`),
        so a single-page `limit=1000` misses older candidates once >1,000 newer
        rows share the status. The first page uses `(status=..., limit=1000)` for
        zero extra overhead on small tables and compatibility with mocks; when a
        full page is returned, up to 4 additional older pages (5,000 rows total
        per status bucket per cleanup run) are fetched via ``created_before``
        (with a bounded `limit=5000` fallback if a test double omits ``created_before``).
        """
        page_limit = self.QUERY_PAGE_LIMIT
        first_page = list(await graph.query(status=status, limit=page_limit) or [])
        if len(first_page) < page_limit or self.MAX_QUERY_PAGES <= 1:
            return first_page

        max_total_limit = page_limit * self.MAX_QUERY_PAGES
        collected: List[Any] = []
        seen_ids: Set[Any] = set()

        def _append_unseen(rows: List[Any]) -> int:
            added = 0
            for item in rows:
                if len(collected) >= max_total_limit:
                    break
                did = getattr(item, "id", None)
                key = did if did is not None else id(item)
                if key not in seen_ids:
                    seen_ids.add(key)
                    collected.append(item)
                    added += 1
            return added

        def _oldest_cursor(rows: List[Any]) -> Optional[datetime]:
            oldest: Optional[datetime] = None
            for item in rows:
                raw_ts = getattr(item, "timestamp", None) or getattr(item, "created_at", None)
                dt = _parse_iso_dt(raw_ts)
                if dt is None:
                    continue
                dt_utc = dt.astimezone(timezone.utc) if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
                if oldest is None or dt_utc < oldest:
                    oldest = dt_utc
            return oldest

        _append_unseen(first_page)
        cursor_dt = _oldest_cursor(first_page)
        if cursor_dt is None:
            wider = list(
                await graph.query(status=status, limit=max_total_limit) or []
            )
            _append_unseen(wider)
            return collected[:max_total_limit]

        fetch_limit = page_limit
        pages_used = 1
        while pages_used < self.MAX_QUERY_PAGES and len(collected) < max_total_limit:
            # created_before executes strict `created_at < $n`; add 1us so rows
            # sharing the boundary timestamp across pages are re-included and
            # deduplicated via `seen_ids` instead of skipped.
            inclusive_before = cursor_dt + timedelta(microseconds=1)
            try:
                next_page = list(
                    await graph.query(
                        status=status,
                        limit=fetch_limit,
                        created_before=inclusive_before,
                    )
                    or []
                )
            except TypeError:
                wider = list(
                    await graph.query(
                        status=status,
                        limit=max_total_limit,
                    )
                    or []
                )
                _append_unseen(wider)
                break
            pages_used += 1
            if not next_page:
                break
            _append_unseen(next_page)
            if len(next_page) < fetch_limit:
                break
            next_cursor = _oldest_cursor(next_page)
            if next_cursor is None:
                break
            if next_cursor < cursor_dt:
                cursor_dt = next_cursor
                fetch_limit = page_limit
            elif fetch_limit < max_total_limit:
                # An entire `fetch_limit` window shares `cursor_dt`; double the
                # window (up to `max_total_limit`) to sweep the whole tie-group
                # before advancing strictly past `cursor_dt`.
                fetch_limit = min(fetch_limit * 2, max_total_limit)
            else:
                cursor_dt = cursor_dt - timedelta(microseconds=1)
                fetch_limit = page_limit

        return collected[:max_total_limit]

    def is_permanent_by_tag(self, discovery) -> bool:
        """Whether a human explicitly marked this entry permanent.

        Separated from `get_lifecycle_policy` because "permanent" was carrying
        two different powers: never auto-archive, AND refuse an explicit
        supersede (`_check_supersedes` in the knowledge handlers). Those are
        not the same claim. A TAG is a deliberate human marking, so vetoing a
        replacement on it is defensible. A TYPE is automatic classification,
        and vetoing on it is wrong for exactly the category this fix restores:
        an architectural decision's normal lifecycle IS revision — the graph
        holds RFCs at v0.2.1, v0.3 and v0.4, each superseding the last. Adding
        the type to PERMANENT_TYPES without this split would have made the
        canonical way to retire an ADR fail with "Cannot supersede permanent
        discovery".
        """
        return bool(set(discovery.tags or []) & PERMANENT_TAGS)

    def get_lifecycle_policy(self, discovery) -> str:
        """
        Determine lifecycle policy for a discovery.

        Returns:
            "permanent" - Never auto-archive
            "standard" - Resolved → Archived after 30 days
            "ephemeral" - Archive after 7 days

        Governs RETENTION only. For whether an entry may be deliberately
        replaced, see `is_permanent_by_tag`.
        """
        # Check for permanent types
        if discovery.type in PERMANENT_TYPES:
            return "permanent"

        # Check for permanent tags
        discovery_tags = set(discovery.tags or [])
        if discovery_tags & PERMANENT_TAGS:
            return "permanent"

        # Check for ephemeral tags
        if discovery_tags & EPHEMERAL_TAGS:
            return "ephemeral"

        # Default to standard lifecycle
        return "standard"

    async def run_cleanup(self, dry_run: bool = False) -> Dict[str, Any]:
        """
        Run full lifecycle cleanup cycle.

        Returns summary of what was archived/moved to cold.
        Set dry_run=True to see what would happen without making changes.

        Each count is of updates the backend confirmed. An update it refused
        or raised on is left out of the count and reported under
        ``failed_updates``, keyed by the count it is missing from, with its
        exact number and a sample of ids; the row keeps its old status and the
        next run tries it again. ``failed_updates`` is empty when nothing
        failed, and always empty in a dry run.

        NOTE: This NEVER deletes. It only moves between tiers.
        """
        now = datetime.now()
        summary = {
            "timestamp": now.isoformat(),
            "dry_run": dry_run,
            "discoveries_archived": 0,
            "discoveries_to_cold": 0,
            "ephemeral_archived": 0,
            "r1_scores_archived": 0,
            "tags_canonicalized": 0,
            "skipped_permanent": 0,
            "discoveries_deleted": 0,  # Always 0 - we don't delete
            "failed_updates": {},
            "philosophy": "Never delete. Archive forever.",
            "errors": []
        }

        def record(counter: str, outcome: PassOutcome) -> None:
            summary[counter] = len(outcome.changed)
            if outcome.failed:
                summary["failed_updates"][counter] = {
                    "count": len(outcome.failed),
                    "ids": outcome.failed[:FAILED_ID_SAMPLE_LIMIT],
                }

        try:
            await self._get_graph()

            # Step 0: Canonicalize tags via the curated semantic synonym map.
            # Formatting fragmentation is fixed at write time by normalize_tags;
            # this catches the semantic residue (db→database, auth→identity) on
            # the active corpus, where the rewrite is visible and auditable.
            record("tags_canonicalized", await self._canonicalize_tags(now, dry_run))

            # Step 1: Archive ephemeral discoveries (7d)
            record("ephemeral_archived", await self._archive_ephemeral(now, dry_run))

            # Step 1b: Archive stale public R1 continuity scores (30d TTL, v3.2-D)
            record("r1_scores_archived", await self._archive_stale_r1_scores(now, dry_run))

            # Step 2: Auto-archive old resolved discoveries (respecting permanent policy)
            archived = await self._archive_old_resolved(now, dry_run)
            record("discoveries_archived", archived)
            summary["skipped_permanent"] = archived.skipped_permanent

            # Step 3: Move very old archived to cold storage
            record("discoveries_to_cold", await self._move_to_cold(now, dry_run))

            # Step 4: NO DELETION - memories persist forever
            summary["discoveries_deleted"] = 0

        except Exception as e:
            summary["errors"].append(str(e))
            logger.error(f"Cleanup error: {e}")

        return summary

    async def _batch_update_status(
        self, graph, discovery_ids: List[str], new_status: str, now: datetime
    ) -> Tuple[List[str], List[str]]:
        """Update status through the active KG backend.

        Returns ``(moved, failed)``: the ids whose move the backend confirmed,
        and the ids it refused or raised on, each in the order given. The
        moves used to be awaited and their result dropped, so a move the
        backend refused was counted, logged and returned as done. Migration
        071's tests record one such case: before 071 the AGE backend refused
        every archive of a row carrying a closure class, and each run reported
        those rows archived while they stayed resolved. A failed row keeps its
        status, and the next run takes it as a candidate again.

        The backend's update_discovery writes knowledge.discoveries itself, so
        there is no second write here. The Postgres backend updates the row
        directly. The AGE backend sets the graph node and syncs the row in the
        same transaction (_sync_updated_discovery_row), or updates the row alone
        when the node is missing or the graph is unavailable.

        A "PG sync" block used to follow this loop. It imported
        get_postgres_backend from src.db.postgres_backend, which has never
        existed, and swallowed the ImportError at debug level, so it never
        ran. It dates from when the AGE update set only the graph node. Made to
        work now, it would be a second write of the same row, and when the AGE
        update failed and rolled back it would still write the row, leaving
        the row and the graph node disagreeing.
        """
        updated_at = now.isoformat()
        moved: List[str] = []
        failed: List[str] = []
        first_reason: Optional[str] = None

        for discovery_id in discovery_ids:
            reason = await _apply_update(graph, discovery_id, {
                "status": new_status,
                "updated_at": updated_at,
            })
            if reason is None:
                moved.append(discovery_id)
            else:
                failed.append(discovery_id)
                first_reason = first_reason or reason

        _warn_failed_updates(
            f"moves to {new_status}", failed, len(discovery_ids), first_reason
        )
        return moved, failed

    async def _canonicalize_tags(self, now: datetime, dry_run: bool) -> PassOutcome:
        """Apply the curated semantic synonym map to the active corpus.

        Scans open + resolved discoveries and rewrites tags whose canonical
        form (``normalize_tags`` then ``apply_semantic_synonyms``) differs from
        what is stored. This is the lifecycle-only semantic layer — write-path
        ``normalize_tags`` deliberately does not merge synonyms. Never deletes;
        only rewrites the ``tags`` list in place.

        Returns the ids whose tags the backend rewrote (in a dry run, the ids
        it would rewrite), and the ids whose rewrite it refused or raised on.
        """
        from src.knowledge_graph import normalize_tags
        from src.knowledge_ontology import apply_semantic_synonyms

        graph = await self._get_graph()
        outcome = PassOutcome()
        attempted = 0
        first_reason: Optional[str] = None

        # Active corpus only — archived/cold rows are not re-queried.
        candidates = []
        for status in ("open", "resolved"):
            candidates.extend(await self._query_status_candidates(graph, status))

        for discovery in candidates:
            current = list(discovery.tags or [])
            if not current:
                continue
            canonical = apply_semantic_synonyms(normalize_tags(current))
            if canonical == current:
                continue
            if dry_run:
                outcome.changed.append(discovery.id)
                continue
            attempted += 1
            reason = await _apply_update(graph, discovery.id, {
                "tags": canonical,
                "updated_at": now.isoformat(),
            })
            if reason is None:
                outcome.changed.append(discovery.id)
            else:
                outcome.failed.append(discovery.id)
                first_reason = first_reason or reason

        _warn_failed_updates("tag rewrites", outcome.failed, attempted, first_reason)
        logger.info(
            "%s tags on %d discoveries via semantic synonym map",
            "[DRY RUN] Would canonicalize" if dry_run else "Canonicalized",
            len(outcome.changed),
        )
        return outcome

    async def _archive_stale_r1_scores(self, now: datetime, dry_run: bool) -> PassOutcome:
        """Archive open public R1 continuity scores older than 30 days.

        Honors the v3.2-D 30-day ``COALESCE(updated_at, created_at)`` TTL
        established in ``src/identity/r1_maintenance.py`` while respecting
        ``get_lifecycle_policy`` (skipping ``permanent``-tagged rows and rows
        already covered by 7-day ``ephemeral`` archival) and reporting per-row
        backend failures through ``PassOutcome``.
        """
        graph = await self._get_graph()
        cutoff = now - timedelta(days=30)

        open_discoveries = await self._query_status_candidates(graph, "open")

        to_archive = []
        for discovery in open_discoveries:
            if getattr(discovery, "type", None) != "trajectory_continuity_score":
                continue
            policy = self.get_lifecycle_policy(discovery)
            if policy in ("permanent", "ephemeral"):
                continue
            effective_ts = (
                getattr(discovery, "updated_at", None)
                or getattr(discovery, "timestamp", None)
            )
            if _is_older_than(effective_ts, cutoff):
                to_archive.append(discovery.id)

        outcome = await self._move_candidates(graph, to_archive, "archived", now, dry_run)

        logger.info(
            f"{'[DRY RUN] Would archive' if dry_run else 'Archived'} "
            f"{len(outcome.changed)} stale public R1 continuity scores{_failed_suffix(outcome)}"
        )
        return outcome

    async def _archive_ephemeral(self, now: datetime, dry_run: bool) -> PassOutcome:
        """Archive ephemeral discoveries older than threshold."""
        graph = await self._get_graph()
        cutoff = now - timedelta(days=self.EPHEMERAL_ARCHIVE_DAYS)

        # Query open discoveries across newest-first pages (up to 5,000 rows)
        open_discoveries = await self._query_status_candidates(graph, "open")

        to_archive = []
        for discovery in open_discoveries:
            policy = self.get_lifecycle_policy(discovery)
            if policy == "ephemeral":
                if _is_older_than(discovery.timestamp, cutoff):
                    to_archive.append(discovery.id)

        outcome = await self._move_candidates(graph, to_archive, "archived", now, dry_run)

        logger.info(
            f"{'[DRY RUN] Would archive' if dry_run else 'Archived'} "
            f"{len(outcome.changed)} ephemeral discoveries{_failed_suffix(outcome)}"
        )
        return outcome

    async def _move_candidates(
        self, graph, candidates: List[str], new_status: str, now: datetime, dry_run: bool
    ) -> PassOutcome:
        """Move the candidates, or in a dry run report them as the would-be moves."""
        if dry_run or not candidates:
            return PassOutcome(changed=list(candidates))
        moved, failed = await self._batch_update_status(graph, candidates, new_status, now)
        return PassOutcome(changed=moved, failed=failed)

    async def _archive_old_resolved(self, now: datetime, dry_run: bool) -> PassOutcome:
        """Archive resolved discoveries older than threshold, respecting permanent policy."""
        graph = await self._get_graph()
        cutoff = now - timedelta(days=self.RESOLVED_TO_ARCHIVED_DAYS)

        # Query resolved discoveries across newest-first pages
        resolved = await self._query_status_candidates(graph, "resolved")

        to_archive = []
        skipped = 0

        for discovery in resolved:
            # Check lifecycle policy
            policy = self.get_lifecycle_policy(discovery)
            if policy == "permanent":
                skipped += 1
                continue

            # Check if resolved_at is old enough
            if _is_older_than(discovery.resolved_at, cutoff):
                to_archive.append(discovery.id)

        outcome = await self._move_candidates(graph, to_archive, "archived", now, dry_run)
        outcome.skipped_permanent = skipped

        logger.info(
            f"{'[DRY RUN] Would archive' if dry_run else 'Archived'} "
            f"{len(outcome.changed)} old resolved discoveries{_failed_suffix(outcome)} "
            f"(skipped {skipped} permanent)"
        )
        return outcome

    async def _move_to_cold(self, now: datetime, dry_run: bool) -> PassOutcome:
        """Move very old archived discoveries to cold storage tier.

        Respects permanent policy for symmetry with ``_archive_old_resolved``:
        the stated philosophy is "permanent → never auto-archive", and moving a
        row to cold takes it out of default search scope (the deeper archival
        step), so a permanent entry that ever lands in ``archived`` — e.g. a
        manual archive, a re-type after archival, or a row stored before the
        resolved→archived permanent-skip existed — must not be buried by the
        cold sweep.
        """
        graph = await self._get_graph()
        cutoff = now - timedelta(days=self.ARCHIVED_TO_COLD_DAYS)

        # Query archived discoveries across newest-first pages
        archived = await self._query_status_candidates(graph, "archived")

        to_cold = []
        for discovery in archived:
            # Permanent entries are never auto-tiered, even out of archived.
            if self.get_lifecycle_policy(discovery) == "permanent":
                continue
            # Check if updated_at (when it was archived) is old enough
            if _is_older_than(discovery.updated_at, cutoff):
                to_cold.append(discovery.id)

        outcome = await self._move_candidates(graph, to_cold, "cold", now, dry_run)

        logger.info(
            f"{'[DRY RUN] Would move to cold' if dry_run else 'Moved to cold'} "
            f"{len(outcome.changed)} very old archived discoveries{_failed_suffix(outcome)}"
        )
        return outcome

    async def _embedding_coverage(self) -> Optional[Dict[str, Any]]:
        """Coverage of the active embeddings table over all discoveries.

        Lifecycle stats span all epochs and include cold rows, so the
        coverage here is the cross-corpus answer (compare with list which
        scopes to current epoch by default). Returns None on failure so the
        caller can decide whether to surface or omit.
        """
        try:
            from src.db import get_db
            from src.embeddings import get_active_table_name
            db = get_db()  # SYNC accessor — `await get_db()` raised TypeError
            table = get_active_table_name()
            # Use the ExecutorPool-wrapped acquire() path (canonical post-PR
            # #218). The old body did `db = await get_db()` (get_db is sync, so
            # this raised "object can't be awaited") then `db._pool.fetchval`;
            # both threw and the except-return-None swallowed it, so coverage
            # surfaced as null on the live backend (fixed 2026-06-20).
            async with db.acquire() as conn:
                total = await conn.fetchval(
                    "SELECT COUNT(*) FROM knowledge.discoveries"
                ) or 0
                with_embeddings = await conn.fetchval(
                    f"SELECT COUNT(*) FROM knowledge.discoveries d "
                    f"WHERE d.id IN (SELECT discovery_id FROM {table})"
                ) or 0
            without = max(0, total - with_embeddings)
            ratio = round(with_embeddings / total, 4) if total else 0.0
            return {
                "with_embeddings": with_embeddings,
                "without_embeddings": without,
                "ratio": ratio,
                "active_table": table,
            }
        except Exception as exc:
            logger.debug(f"lifecycle embedding coverage probe failed: {exc}")
            return None

    async def get_lifecycle_stats(self) -> Dict[str, Any]:
        """Get statistics about discovery lifecycle."""
        graph = await self._get_graph()
        now = datetime.now()

        # Get all discoveries by status
        open_discoveries = await graph.query(status="open", limit=10000)
        resolved_discoveries = await graph.query(status="resolved", limit=10000)
        archived_discoveries = await graph.query(status="archived", limit=10000)
        cold_discoveries = await graph.query(status="cold", limit=10000)

        open_count = len(open_discoveries)
        resolved_count = len(resolved_discoveries)
        archived_count = len(archived_discoveries)
        cold_count = len(cold_discoveries)

        # Count by policy
        policy_counts = {"permanent": 0, "standard": 0, "ephemeral": 0}
        for d in open_discoveries + resolved_discoveries:
            policy = self.get_lifecycle_policy(d)
            policy_counts[policy] += 1

        # Count old resolved (candidates for archival)
        cutoff_resolved = (now - timedelta(days=self.RESOLVED_TO_ARCHIVED_DAYS)).isoformat()
        old_resolved = sum(
            1 for d in resolved_discoveries
            if d.resolved_at and d.resolved_at < cutoff_resolved
            and self.get_lifecycle_policy(d) != "permanent"
        )

        # Count old archived (candidates for cold)
        cutoff_archived = (now - timedelta(days=self.ARCHIVED_TO_COLD_DAYS)).isoformat()
        old_archived = sum(
            1 for d in archived_discoveries
            if d.updated_at and d.updated_at < cutoff_archived
            and self.get_lifecycle_policy(d) != "permanent"
        )

        # Count ephemeral ready to archive
        cutoff_ephemeral = (now - timedelta(days=self.EPHEMERAL_ARCHIVE_DAYS)).isoformat()
        old_ephemeral = sum(
            1 for d in open_discoveries
            if d.timestamp and d.timestamp < cutoff_ephemeral
            and self.get_lifecycle_policy(d) == "ephemeral"
        )

        return {
            "total_discoveries": open_count + resolved_count + archived_count + cold_count,
            "by_status": {
                "open": open_count,
                "resolved": resolved_count,
                "archived": archived_count,
                "cold": cold_count,
            },
            "by_policy": policy_counts,
            "lifecycle_candidates": {
                "ephemeral_ready_to_archive": old_ephemeral,
                "resolved_ready_to_archive": old_resolved,
                "archived_ready_for_cold": old_archived,
                "ready_to_delete": 0,  # NEVER - we don't delete memories
            },
            "thresholds_days": {
                "ephemeral_to_archived": self.EPHEMERAL_ARCHIVE_DAYS,
                "resolved_to_archived": self.RESOLVED_TO_ARCHIVED_DAYS,
                "archived_to_cold": self.ARCHIVED_TO_COLD_DAYS,
                "deletion": "NEVER - memories persist forever",
            },
            "policy_definitions": {
                "permanent_types": list(PERMANENT_TYPES),
                "permanent_tags": list(PERMANENT_TAGS),
                "ephemeral_tags": list(EPHEMERAL_TAGS),
            },
            "philosophy": "Never delete. Archive to cold. Query with include_cold=true.",
            # Scope marker (#165) — same-name fields on list_knowledge_graph
            # report a different scope (raw status aggregate, epoch-current).
            # Surface here so callers comparing the two know which is which.
            "scope": {
                "kind": "lifecycle_buckets",
                "epoch_scope": "all",
                "including_cold": True,
                "note": (
                    "Sums {open, resolved, archived, cold} from per-status "
                    "queries across all epochs. Does not surface 'superseded' "
                    "as a top-level bucket (those rows are absorbed by the "
                    "supersede_chain). Compare with knowledge action=list."
                ),
            },
            "embedding_coverage": await self._embedding_coverage(),
        }


# Convenience function for MCP handler
async def _refresh_knowledge_nodes_gauge() -> None:
    """Set the KNOWLEDGE_NODES_TOTAL gauge from an absolute COUNT(*).

    Runs in the KG lifecycle background context (asyncpg-safe), NOT in the
    DB-free /metrics scrape handler. Best-effort: a metrics/DB hiccup must not
    fail the lifecycle sweep.
    """
    try:
        from src.db import get_db
        from src.metrics_registry import KNOWLEDGE_NODES_TOTAL

        db = get_db()
        async with db.acquire() as conn:
            total = await conn.fetchval("SELECT COUNT(*) FROM knowledge.discoveries") or 0
        KNOWLEDGE_NODES_TOTAL.set(total)
    except Exception as exc:  # noqa: BLE001 — telemetry must not break the sweep
        logger.debug(f"knowledge_nodes gauge refresh skipped: {exc}")


async def run_kg_lifecycle_cleanup(dry_run: bool = False) -> Dict[str, Any]:
    """Run knowledge graph lifecycle cleanup."""
    lifecycle = KnowledgeGraphLifecycle()
    result = await lifecycle.run_cleanup(dry_run=dry_run)
    errors = result.get("errors") or []
    failed = _failed_update_total(result)
    if errors:
        _record_kg_lifecycle_status(status="error", last_error=str(errors[0]))
    elif failed:
        # The run finished, but some rows it meant to change are unchanged.
        by_pass = ", ".join(
            f"{counter} {entry['count']}"
            for counter, entry in result["failed_updates"].items()
        )
        _record_kg_lifecycle_status(
            status="degraded",
            last_error=f"{failed} lifecycle updates failed ({by_pass})",
        )
    else:
        _record_kg_lifecycle_status(status="healthy")
    await _refresh_knowledge_nodes_gauge()
    return result


async def get_kg_lifecycle_stats() -> Dict[str, Any]:
    """Get knowledge graph lifecycle statistics."""
    lifecycle = KnowledgeGraphLifecycle()
    return await lifecycle.get_lifecycle_stats()


# Staleness thresholds (days)
AUDIT_HEALTHY_DAYS = 7
AUDIT_AGING_DAYS = 14
AUDIT_STALE_DAYS = 30
AUDIT_SUMMARY_MAX_CHARS = 240
# Match the shared MCP serializer's 100-item list cap so the optional local-LLM
# prompt never exceeds ~100 entries or assesses rows the caller cannot see.
AUDIT_MODEL_MAX_ENTRIES = 100


def _bound_audit_summary(summary: Any, limit: int = AUDIT_SUMMARY_MAX_CHARS) -> tuple[str, bool]:
    """Bound an oversized audit summary to at most ``limit`` characters.

    Summaries at or under ``limit`` characters are returned verbatim so
    ``summary_truncated`` is set if and only if the stored summary was cut.
    Oversized summaries cut at the last whitespace character in the second half
    of the budget (or hard-cut at ``limit - 1`` characters when none exists)
    and append ``…``. Bounding keeps ``top_stale`` entries and the optional
    local-LLM assessment prompt compact while signaling callers to open
    ``knowledge(action='details')`` when ``summary_truncated`` is true.
    """
    if not isinstance(summary, str):
        return "", False
    if len(summary) <= limit:
        return summary, False
    prefix = summary[: limit - 1]
    min_cutoff = limit // 2
    for idx in range(len(prefix) - 1, min_cutoff - 1, -1):
        if prefix[idx].isspace():
            prefix = prefix[:idx]
            break
    return prefix.rstrip() + "…", True


def _score_discovery(discovery, lifecycle: KnowledgeGraphLifecycle) -> Dict[str, Any]:
    """Score a single discovery for staleness."""
    now = datetime.now()

    age_days = 0
    try:
        created = datetime.fromisoformat(discovery.timestamp.replace("Z", "+00:00")) if discovery.timestamp else now
        age_days = (now - created.replace(tzinfo=None)).days
    except (ValueError, TypeError):
        pass

    last_activity_days = age_days
    if getattr(discovery, "updated_at", None):
        try:
            updated = datetime.fromisoformat(discovery.updated_at.replace("Z", "+00:00"))
            last_activity_days = (now - updated.replace(tzinfo=None)).days
        except (ValueError, TypeError):
            pass

    responses = getattr(discovery, "responses_from", []) or []
    related = getattr(discovery, "related_to", []) or []
    activity_score = len(responses) + len(related)

    # Bucket classification.
    #
    # Both link kinds count as "alive in the system":
    #   - responses_from = active conversation (someone replied)
    #   - related_to     = structural anchor (someone cross-referenced)
    # An entry that's heavily cited via related_to but never replied to is
    # still load-bearing — keeping the healthy guard symmetric in both link
    # types prevents foundational notes from sliding into candidate_for_archive
    # just because nobody responded to them.
    if last_activity_days <= AUDIT_HEALTHY_DAYS or activity_score > 0:
        bucket = "healthy"
    elif last_activity_days <= AUDIT_AGING_DAYS:
        bucket = "aging"
    elif last_activity_days <= AUDIT_STALE_DAYS:
        bucket = "stale"
    else:
        bucket = "candidate_for_archive"

    # Permanent entries are always healthy
    if lifecycle.get_lifecycle_policy(discovery) == "permanent":
        bucket = "healthy"

    summary, summary_truncated = _bound_audit_summary(getattr(discovery, "summary", ""))
    entry: Dict[str, Any] = {
        "id": discovery.id,
        "summary": summary,
        "type": getattr(discovery, "type", ""),
        "agent_id": getattr(discovery, "agent_id", None),
        "age_days": age_days,
        "last_activity_days": last_activity_days,
        "activity_score": activity_score,
        "bucket": bucket,
        "tags": getattr(discovery, "tags", []) or [],
    }
    if summary_truncated:
        entry["summary_truncated"] = True
    return entry


# How many exclusion values one audit call may carry, and how long each may be.
AUDIT_EXCLUDE_MAX_VALUES = 50
AUDIT_EXCLUDE_MAX_CHARS = 128


class AuditExclusionError(ValueError):
    """An exclude_types / exclude_tags value the audit will not act on."""


def _audit_exclusion_values(values: Any, name: str, *, wildcard: bool) -> List[str]:
    """Validated, lower-cased, de-duplicated exclusion values.

    A value the audit cannot use is an error, not a value dropped: a caller
    whose list was silently shortened would be told its exclusions applied
    while the entries it meant to leave out kept the head of the list.
    """
    if values is None:
        return []
    if isinstance(values, str) or not isinstance(values, (list, tuple)):
        raise AuditExclusionError(f"{name} must be a list of strings")
    if len(values) > AUDIT_EXCLUDE_MAX_VALUES:
        raise AuditExclusionError(
            f"{name} takes at most {AUDIT_EXCLUDE_MAX_VALUES} values, got {len(values)}"
        )
    cleaned: List[str] = []
    for value in values:
        if not isinstance(value, str):
            raise AuditExclusionError(f"{name} must be a list of strings")
        text = value.strip().lower()
        if not text:
            raise AuditExclusionError(f"{name} has an empty value")
        if len(text) > AUDIT_EXCLUDE_MAX_CHARS:
            raise AuditExclusionError(
                f"{name} values are at most {AUDIT_EXCLUDE_MAX_CHARS} characters"
            )
        if wildcard:
            while "**" in text:
                text = text.replace("**", "*")
            if not text.replace("*", ""):
                raise AuditExclusionError(
                    f"{name} value {value!r} has no literal character: it would "
                    "leave out every tagged entry"
                )
        elif "*" in text:
            raise AuditExclusionError(f"{name} values are exact; * is read only in exclude_tags")
        if text not in cleaned:
            cleaned.append(text)
    return cleaned


def _star_match(pattern: str, text: str) -> bool:
    """Whether ``text`` matches ``pattern``, where ``*`` is any run of characters.

    Whole-string match, no other wildcard, no regular expression: each literal
    piece is found at its leftmost position after the previous one, which is
    linear in the two lengths.
    """
    if "*" not in pattern:
        return pattern == text
    pieces = pattern.split("*")
    first, last, middle = pieces[0], pieces[-1], pieces[1:-1]
    if len(text) < len(first) + len(last):
        return False
    if not text.startswith(first) or not text.endswith(last):
        return False
    position, end = len(first), len(text) - len(last)
    for piece in middle:
        if not piece:
            continue
        found = text.find(piece, position, end)
        if found < 0:
            return False
        position = found + len(piece)
    return True


def _audit_entry_excluded(
    entry: Dict[str, Any], types: List[str], tag_patterns: List[str]
) -> bool:
    """Whether a scored entry matches any exclusion (types and tags combine by OR).

    Types match exactly. A tag pattern matches one whole tag.
    """
    if types:
        entry_type = entry.get("type")
        if isinstance(entry_type, str) and entry_type.strip().lower() in types:
            return True
    if tag_patterns:
        tags = entry.get("tags")
        if isinstance(tags, (list, tuple, set, frozenset)):
            for tag in tags:
                if not isinstance(tag, str):
                    continue
                low = tag.strip().lower()
                if any(_star_match(pattern, low) for pattern in tag_patterns):
                    return True
    return False


async def run_kg_audit(
    scope: str = "open",
    top_n: int = 10,
    use_model: bool = False,
    agent_id: Optional[str] = None,
    exclude_types: Any = None,
    exclude_tags: Any = None,
) -> Dict[str, Any]:
    """
    Audit the knowledge graph for staleness.

    Read-only: scores entries by age/activity, groups into health buckets.
    Optionally asks the local model (call_local_llm) to assess stale entries.

    Args:
        scope: "open" (default), "all", "by_agent"
        top_n: Number of stale entries to return in detail
        use_model: If True, feed stale entries to the local model for a
            relevance check. Housekeeping about the graph, so it bills no
            Energy to the caller (see llm_delegation's module docstring).
        agent_id: Filter by agent (used when scope="by_agent")
        exclude_types: Entry types to leave out of ``top_stale`` (exact).
        exclude_tags: Tags to leave out of ``top_stale``; ``*`` matches any
            run of characters within one tag.

    The exclusions shape only ``top_stale``. ``buckets`` and ``total_audited``
    still count every entry scored. They are applied before the list is cut to
    ``top_n``, so a caller that will not act on some entries can still reach
    the ones behind them: the list is oldest first and has no cursor, and
    entries a caller leaves alone would otherwise hold its head for good.

    Raises:
        AuditExclusionError: an exclusion value the audit will not act on.

    Returns:
        Structured audit report with bucket counts and top stale entries.
        ``top_stale_matching_total`` is how many stale or candidate entries
        the list was cut from, after exclusions. ``top_stale_truncated`` says
        whether the cut to ``top_n`` left any of them out. Under
        ``top_stale_exclusions``, ``excluded_count`` is how many entries the
        exclusions left out (each once), and ``applied_types`` /
        ``applied_tags`` echo the filters as read: they are the request, not
        what matched. ``top_stale_matching_total + excluded_count`` equals
        ``buckets["stale"] + buckets["candidate_for_archive"]``.
    """
    excluded_types = _audit_exclusion_values(exclude_types, "exclude_types", wildcard=False)
    excluded_tags = _audit_exclusion_values(exclude_tags, "exclude_tags", wildcard=True)
    from src.knowledge_graph import get_knowledge_graph
    graph = await get_knowledge_graph()
    lifecycle = KnowledgeGraphLifecycle()
    now = datetime.now()

    # Query based on scope
    discoveries = []
    if scope == "open":
        discoveries = await graph.query(status="open", limit=10000)
    elif scope == "all":
        for status in ("open", "resolved", "archived"):
            discoveries.extend(await graph.query(status=status, limit=5000))
    elif scope == "by_agent" and agent_id:
        all_open = await graph.query(status="open", limit=10000)
        discoveries = [d for d in all_open if getattr(d, "agent_id", None) == agent_id]
    else:
        discoveries = await graph.query(status="open", limit=10000)

    # Score each discovery
    scored = [_score_discovery(d, lifecycle) for d in discoveries]

    # Aggregate into buckets
    buckets: Dict[str, int] = {"healthy": 0, "aging": 0, "stale": 0, "candidate_for_archive": 0}
    for s in scored:
        buckets[s["bucket"]] = buckets.get(s["bucket"], 0) + 1

    # Top stale entries (stale + candidate_for_archive, sorted by last_activity_days desc).
    # Clamp only the lower bound so negative top_n never triggers Python negative slicing;
    # upper-bound list truncation stays in the shared MCP serializer (see docs/guides/kg-audit-limits.md).
    stale_entries = [s for s in scored if s["bucket"] in ("stale", "candidate_for_archive")]
    stale_entries.sort(key=lambda x: x["last_activity_days"], reverse=True)
    excluded_count = 0
    if excluded_types or excluded_tags:
        listed = [
            s for s in stale_entries
            if not _audit_entry_excluded(s, excluded_types, excluded_tags)
        ]
        excluded_count = len(stale_entries) - len(listed)
        stale_entries = listed
    top_stale = stale_entries[: max(0, top_n)]

    # Optional model assessment
    model_assessment = None
    if use_model and top_stale:
        try:
            from src.mcp_handlers.support.llm_delegation import call_local_llm

            prompt_lines = ["Given these knowledge graph entries, which are still relevant and which should be archived?\n"]
            for entry in top_stale[:AUDIT_MODEL_MAX_ENTRIES]:
                prompt_lines.append(
                    f"- [{entry['id'][:8]}] {entry['summary']} "
                    f"(age: {entry['age_days']}d, type: {entry['type']}, "
                    f"last activity: {entry['last_activity_days']}d ago)"
                )
            prompt_lines.append("\nFor each, reply: KEEP or ARCHIVE with a brief reason.")

            # None when the local model is unavailable, refused (the endpoint
            # does not classify local) or slow. 45s (+5s executor slack inside
            # call_local_llm) stays under audit_knowledge_graph's 60s handler
            # timeout, so a slow model costs the assessment, not the audit.
            model_assessment = await call_local_llm(
                prompt="\n".join(prompt_lines),
                max_tokens=1000,
                timeout=45.0,
            )
        except Exception as e:
            logger.warning(f"Model assessment failed during audit: {e}")
            model_assessment = f"(model unavailable: {e})"

    return {
        "timestamp": now.isoformat(),
        "scope": scope,
        "total_audited": len(scored),
        "buckets": buckets,
        "top_stale": top_stale,
        "top_stale_matching_total": len(stale_entries),
        "top_stale_truncated": len(top_stale) < len(stale_entries),
        "top_stale_exclusions": {
            "excluded_count": excluded_count,
            "applied_types": excluded_types,
            "applied_tags": excluded_tags,
        },
        "model_assessment": model_assessment,
        "thresholds": {
            "healthy_days": AUDIT_HEALTHY_DAYS,
            "aging_days": AUDIT_AGING_DAYS,
            "stale_days": AUDIT_STALE_DAYS,
        },
    }


async def kg_lifecycle_background_task(interval_hours: float = 24.0):
    """
    Background task that periodically runs lifecycle cleanup.

    Archives ephemeral notes older than 7 days, resolved entries older
    than 30 days, and moves old archived entries to cold storage.

    Args:
        interval_hours: How often to run cleanup (default: 24 hours)
    """
    logger.info(f"KG lifecycle background task started (interval: {interval_hours}h)")

    while True:
        try:
            await asyncio.sleep(interval_hours * 3600)

            logger.info("Running KG lifecycle cleanup...")
            result = await run_kg_lifecycle_cleanup(dry_run=False)

            archived = result.get("ephemeral_archived", 0) + result.get("discoveries_archived", 0)
            cold = result.get("discoveries_to_cold", 0)
            failed = _failed_update_total(result)
            if archived > 0 or cold > 0 or failed > 0:
                logger.info(
                    f"KG lifecycle: archived {archived} entries, "
                    f"moved {cold} to cold"
                    + (f", {failed} updates failed" if failed else "")
                )
            else:
                logger.debug("KG lifecycle: nothing to clean up")

        except asyncio.CancelledError:
            logger.info("KG lifecycle background task cancelled")
            break
        except Exception as e:
            logger.error(f"KG lifecycle error: {e}", exc_info=True)
            _record_kg_lifecycle_status(status="error", last_error=str(e))
            # Don't crash the background task on errors
            await asyncio.sleep(60)
