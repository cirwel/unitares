"""Knowledge graph operations mixin for PostgresBackend."""

from __future__ import annotations

import inspect
import json
import re
from datetime import datetime
from typing import Any, Awaitable, Callable, Dict, List, Optional

from src.logging_utils import get_logger

logger = get_logger(__name__)


class SupersedesEdgeRejectedError(ValueError):
    """Raised when an in-transaction supersession edge must roll back the txn."""


async def acquire_supersedes_advisory_lock(conn: Any) -> None:
    """Serialize supersession writers before touching discovery rows or edges."""
    await conn.execute(
        "SELECT pg_advisory_xact_lock(hashtext($1), hashtext($2))",
        "knowledge.discovery_edges",
        "supersedes",
    )


async def insert_supersedes_edge_or_raise(
    db: Any,
    conn: Any,
    new_id: str,
    old_id: str,
    *,
    mark_age_mirror_pending: bool = False,
) -> None:
    """Persist ``new_id -> old_id`` inside ``conn``'s txn, raising to roll back if rejected."""
    edge_fn = getattr(db, "_insert_supersedes_edge_in_tx", None)
    if edge_fn is None or not inspect.iscoroutinefunction(edge_fn):
        return
    edge_res = await edge_fn(conn, new_id, old_id)
    if isinstance(edge_res, dict) and not edge_res.get("success", True):
        raise SupersedesEdgeRejectedError(
            edge_res.get("error") or "Supersession edge rejected"
        )
    if mark_age_mirror_pending:
        mark_fn = getattr(db, "kg_mark_age_mirror_pending_in_tx", None)
        if inspect.iscoroutinefunction(mark_fn):
            await mark_fn(conn, new_id, old_id)


# PostgreSQL's built-in `english.stop` list (127 words from
# share/tsearch_data/english.stop). Used to guard hyphenated-compound
# normalization so stopword-heavy compounds like `in-memory`, `read-only`,
# `follow-up`, or `check-in` are not rewritten into single-lexeme phrases
# (`"in memory"` -> `'memori'`) that would over-match unrelated documents.
_PG_ENGLISH_STOPWORDS = frozenset({
    "i", "me", "my", "myself", "we", "our", "ours", "ourselves",
    "you", "your", "yours", "yourself", "yourselves",
    "he", "him", "his", "himself", "she", "her", "hers", "herself",
    "it", "its", "itself", "they", "them", "their", "theirs", "themselves",
    "what", "which", "who", "whom", "this", "that", "these", "those",
    "am", "is", "are", "was", "were", "be", "been", "being",
    "have", "has", "had", "having", "do", "does", "did", "doing",
    "a", "an", "the", "and", "but", "if", "or", "because", "as", "until",
    "while", "of", "at", "by", "for", "with", "about", "against", "between",
    "into", "through", "during", "before", "after", "above", "below",
    "to", "from", "up", "down", "in", "out", "on", "off", "over", "under",
    "again", "further", "then", "once", "here", "there", "when", "where",
    "why", "how", "all", "any", "both", "each", "few", "more", "most",
    "other", "some", "such", "no", "nor", "not", "only", "own", "same",
    "so", "than", "too", "very", "s", "t", "can", "will", "just", "don",
    "should", "now",
})

# Matches standalone ASCII alphanumeric hyphenated compounds (e.g.
# VERIFIER-SPEC, SPEC-v1, bge-m3, github-outcome-observer). Deliberately
# excludes leading `-` (negations / CLI flags), `--`, underscores `_`
# (Postgres splits hwords at `_` and shifts lexeme positions), and
# path/URL/punctuation characters (`/`, `.`, `:`, `@`).
_HYPHEN_COMPOUND_RE = re.compile(r"^[A-Za-z0-9]+(?:-[A-Za-z0-9]+)+$")
_HAS_ASCII_LETTER_RE = re.compile(r"[A-Za-z]")
# PostgreSQL's default parser lexes standalone `^\d+[eE]\d+` as a scientific-
# notation `float` and splits off any trailing letters (`7e3a` -> `'7e3'` + `'a'`),
# whereas inside an indexed compound (`commit-7e3a`, UUID segment `-4e9a-`) it
# stays one lexeme (`'7e3a'`). Likewise a leading `^\d+[eE]$` before a digit-
# starting segment (`1e-3a-foo`) lexes as a negative-exponent float (`'1e-3'`).
_SCI_NOTATION_PART_RE = re.compile(r"^\d+[eE]\d+")
_SCI_EXP_HEAD_RE = re.compile(r"^\d+[eE]$")
_QUERY_TOKEN_RE = re.compile(r'"[^"]*"|\S+')


def _normalize_hyphenated_token(token: str) -> str:
    r"""Rewrite an eligible hyphenated compound into a quoted phrase.

    PostgreSQL's ``english`` FTS parser indexes ``VERIFIER-SPEC-v1`` with a
    whole-compound ``asciihword`` lexeme (``'verifier-spec-v1':1``) followed by
    its component lexemes (``'verifi':2 'spec':3 'v1':4``). Searching raw
    ``VERIFIER-SPEC`` produces ``'verifier-spec' <-> 'verifi' <-> 'spec'``,
    which fails to match the longer compound even though its parts are adjacent.

    Rewriting ``VERIFIER-SPEC`` to ``"VERIFIER SPEC"`` emits ``'verifi' <-> 'spec'``,
    matching the longer compound, the exact compound, and spaced prose while
    preserving word order.

    Guardrails (verified against PostgreSQL's ``english`` parser):
    - Existing quoted phrases (``"..."``) stay untouched so inner word offsets
      are never shifted around ``asciihword`` positions.
    - Every ``-``-separated segment must contain an ASCII letter (so pure-digit
      segments like ``pr-123``, ``tier-1``, ``v1-2``, ``2026-11-25``, or
      ``agent-1234-abcd``, where Postgres emits signed-int lexemes ``'-123'``,
      stay untouched).
    - No segment may start with scientific notation (``^\d+[eE]\d+``, e.g. hex
      segments like ``commit-7e3a`` or UUID segments like ``agent-4e9a-beef``),
      and the leading pair may not form a negative exponent (``1e-3a-foo``),
      because Postgres parses those as ``float`` tokens standalone while keeping
      them intact inside compounds.
    - At least two segments must be non-stopwords in ``english.stop`` (so
      ``in-memory``, ``read-only``, ``follow-up``, and ``check-in`` stay
      untouched instead of collapsing to a single-word match).
    """
    if token.startswith('"') or not _HYPHEN_COMPOUND_RE.match(token):
        return token
    parts = token.split("-")
    if not all(_HAS_ASCII_LETTER_RE.search(part) for part in parts):
        return token
    if any(_SCI_NOTATION_PART_RE.match(part) for part in parts):
        return token
    if _SCI_EXP_HEAD_RE.match(parts[0]) and parts[1][0].isdigit():
        return token
    non_stopwords = sum(1 for part in parts if part.lower() not in _PG_ENGLISH_STOPWORDS)
    if non_stopwords < 2:
        return token
    return '"' + " ".join(parts) + '"'


def _apply_operator(query: str, operator: str = "AND") -> str:
    """Join multi-term queries with the given operator for websearch_to_tsquery.

    Preserves quoted phrases, existing operators, and negations (-). Rewrites
    eligible unquoted hyphenated compounds (e.g. ``VERIFIER-SPEC`` ->
    ``"VERIFIER SPEC"``) so PostgreSQL's ``asciihword`` exact-compound lexeme
    does not block prefix/sub-compound matches like ``VERIFIER-SPEC-v1``.
    Single-term queries are returned unchanged (after compound normalization).
    AND is the default — earlier OR-default drowned paraphrased queries in
    common-token noise (issue #165 #1).

    Callers wanting recall over precision pass operator="OR", typically as a
    fallback after AND returns zero hits.
    """
    op = operator.upper()
    if op not in ("AND", "OR"):
        op = "AND"
    normalized = _QUERY_TOKEN_RE.sub(lambda m: _normalize_hyphenated_token(m.group()), query)
    tokens = [m.group() for m in _QUERY_TOKEN_RE.finditer(normalized)]
    # If query already contains explicit standalone operators, leave structure as-is
    if any(t in ("OR", "AND") for t in tokens):
        return normalized
    if len(tokens) <= 1:
        return normalized
    return f" {op} ".join(tokens)


# Backwards-compat shim. Older imports expect _or_default_query; route them
# through the new operator-aware helper with operator="OR" so behavior is
# identical to the pre-#165 implementation.
def _or_default_query(query: str) -> str:
    return _apply_operator(query, operator="OR")


class KnowledgeGraphMixin:
    """Knowledge graph (PostgreSQL FTS) discovery operations."""

    async def kg_read_change_notices(self, recipient, receipts, gap_receipt, muted):
        """Maintain one process's delivery hints and read without claiming them.

        The existing shared graph is publicly readable; current row membership
        is checked as well as the caller-proven recipient supplied by the handler.
        Future row ACLs must extend this check alongside get/details.
        """
        async with self.acquire() as conn:
            async with conn.transaction():
                await conn.execute("SET LOCAL statement_timeout = '250ms'")
                await conn.execute("SELECT knowledge.trim_change_notices($1)", recipient)
                if receipts:
                    # A concurrent mutation rotates the revision. A late ack cannot
                    # erase it, and a guessed receipt never acknowledges another UUID.
                    await conn.execute(
                        "DELETE FROM knowledge.change_notices WHERE recipient=$1 AND revision=ANY($2::uuid[])",
                        recipient, receipts,
                    )
                if gap_receipt:
                    await conn.execute(
                        "UPDATE knowledge.notice_preferences SET gap_token=NULL WHERE recipient=$1 AND gap_token=$2",
                        recipient, gap_receipt,
                    )
                if muted is not None:
                    await conn.execute("UPDATE knowledge.notice_preferences SET muted=$2 WHERE recipient=$1", recipient, muted)
                prefs = await conn.fetchrow("SELECT muted, gap_token FROM knowledge.notice_preferences WHERE recipient=$1", recipient)
                rows = [] if prefs["muted"] else await conn.fetch(
                    """SELECT n.discovery_id, n.revision, n.change_kind, n.changed_fields
                       FROM knowledge.change_notices n JOIN knowledge.discoveries d ON d.id=n.discovery_id
                       WHERE n.recipient=$1 AND (d.agent_id=$1 OR ('notify-agent-' || $1)=ANY(d.tags))
                       ORDER BY n.changed_at, n.discovery_id LIMIT 4""", recipient,
                )
        return dict(prefs), [dict(row) for row in rows]

    async def kg_add_discovery(self, discovery, *, must_be_new: bool = False) -> None:
        """Add a discovery to the knowledge graph.

        By default this is an upsert: a row with the same id is updated in
        place, which deterministic-id writers (topic rollups) rely on. With
        ``must_be_new=True`` the insert refuses an id that already exists and
        raises ``DiscoveryIdCollision`` without writing, so a freshly minted
        timestamp id can never replace another entry.
        """
        from datetime import datetime as dt
        from src.knowledge_graph import (
            DiscoveryIdCollision,
            closure_evidence_to_json,
            normalize_tags,
        )

        if hasattr(discovery, 'tags') and discovery.tags:
            discovery.tags = normalize_tags(discovery.tags)

        async with self.acquire() as conn:
            response_to_id = None
            response_type = None
            if hasattr(discovery, 'response_to') and discovery.response_to:
                response_to_id = discovery.response_to.discovery_id
                response_type = discovery.response_to.response_type

            created_at = None
            if hasattr(discovery, 'timestamp') and discovery.timestamp:
                ts = discovery.timestamp
                if isinstance(ts, str):
                    try:
                        created_at = dt.fromisoformat(ts.replace('Z', '+00:00'))
                    except ValueError:
                        created_at = dt.now()
                elif isinstance(ts, dt):
                    created_at = ts
                else:
                    created_at = dt.now()

            from config.governance_config import GovernanceConfig
            insert_sql = """
                INSERT INTO knowledge.discoveries (
                    id, agent_id, type, summary, details, tags, severity, status,
                    references_files, related_to, response_to_id, response_type,
                    provenance, provenance_chain, created_at, epoch,
                    closure_class, closure_evidence, confidence
                ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14, $15, $16, $17, $18, $19)
            """
            upsert_sql = insert_sql + """
                ON CONFLICT (id) DO UPDATE SET
                    summary = EXCLUDED.summary,
                    details = EXCLUDED.details,
                    tags = EXCLUDED.tags,
                    status = EXCLUDED.status,
                    related_to = EXCLUDED.related_to,
                    response_to_id = EXCLUDED.response_to_id,
                    response_type = EXCLUDED.response_type,
                    provenance_chain = EXCLUDED.provenance_chain,
                    closure_class = EXCLUDED.closure_class,
                    closure_evidence = EXCLUDED.closure_evidence,
                    confidence = EXCLUDED.confidence,
                    updated_at = now()
            """
            insert_only_sql = insert_sql + """
                ON CONFLICT (id) DO NOTHING
                RETURNING id
            """
            args = (
                discovery.id,
                discovery.agent_id,
                discovery.type,
                discovery.summary,
                discovery.details or "",
                discovery.tags or [],
                discovery.severity or "low",
                discovery.status or "open",
                discovery.references_files or [],
                discovery.related_to or [],
                response_to_id,
                response_type,
                json.dumps(discovery.provenance) if discovery.provenance else None,
                json.dumps(discovery.provenance_chain) if discovery.provenance_chain else None,
                created_at,
                GovernanceConfig.CURRENT_EPOCH,
                # The pair a classified node carries, as the update paths
                # store it; the upsert follows status, as above.
                getattr(discovery, 'closure_class', None),
                closure_evidence_to_json(getattr(discovery, 'closure_evidence', None)),
                getattr(discovery, 'confidence', None),
            )
            from src.knowledge_notices import proven_recipient, set_notice_actor

            actor = proven_recipient()

            async def _sync_tags_and_edges() -> None:
                tags_list = list(discovery.tags or [])
                if not must_be_new:
                    if tags_list:
                        await conn.execute(
                            """
                            DELETE FROM knowledge.discovery_tags
                            WHERE discovery_id = $1 AND NOT (tag = ANY($2::text[]))
                            """,
                            discovery.id,
                            tags_list,
                        )
                    else:
                        await conn.execute(
                            "DELETE FROM knowledge.discovery_tags WHERE discovery_id = $1",
                            discovery.id,
                        )
                if tags_list:
                    await conn.executemany(
                        """
                        INSERT INTO knowledge.discovery_tags (discovery_id, tag)
                        VALUES ($1, $2)
                        ON CONFLICT (discovery_id, tag) DO NOTHING
                        """,
                        [(discovery.id, tag) for tag in tags_list],
                    )

                related_targets = [
                    rid for rid in (discovery.related_to or [])
                    if rid and rid != discovery.id
                ]
                if not must_be_new:
                    # Prune only removed related edges so retained manually curated
                    # edges keep their explicit weight and metadata.
                    if related_targets:
                        await conn.execute(
                            """
                            DELETE FROM knowledge.discovery_edges
                            WHERE src_id = $1
                              AND edge_type = 'related'
                              AND NOT (dst_id = ANY($2::text[]))
                            """,
                            discovery.id,
                            related_targets,
                        )
                    else:
                        await conn.execute(
                            """
                            DELETE FROM knowledge.discovery_edges
                            WHERE src_id = $1 AND edge_type = 'related'
                            """,
                            discovery.id,
                        )
                    if response_to_id:
                        await conn.execute(
                            """
                            DELETE FROM knowledge.discovery_edges
                            WHERE src_id = $1
                              AND edge_type = 'responds_to'
                              AND dst_id <> $2
                            """,
                            discovery.id,
                            response_to_id,
                        )
                    else:
                        await conn.execute(
                            """
                            DELETE FROM knowledge.discovery_edges
                            WHERE src_id = $1 AND edge_type = 'responds_to'
                            """,
                            discovery.id,
                        )

                candidate_dsts = list({*related_targets, *([response_to_id] if response_to_id else [])})
                if candidate_dsts:
                    existing = await conn.fetch(
                        "SELECT id FROM knowledge.discoveries WHERE id = ANY($1::text[])",
                        candidate_dsts,
                    )
                    existing_set = {r["id"] for r in existing}
                    if response_to_id and response_to_id in existing_set:
                        await conn.execute(
                            """
                            INSERT INTO knowledge.discovery_edges (
                                src_id, dst_id, edge_type, response_type, weight,
                                created_at, created_by, metadata
                            ) VALUES ($1, $2, 'responds_to', $3, 1.0, $4, $5, NULL)
                            ON CONFLICT (src_id, dst_id, edge_type) DO UPDATE SET
                                response_type = EXCLUDED.response_type
                            """,
                            discovery.id,
                            response_to_id,
                            response_type,
                            created_at,
                            discovery.agent_id,
                        )
                    related_rows = [
                        (
                            discovery.id,
                            related_id,
                            created_at,
                            discovery.agent_id,
                        )
                        for related_id in related_targets
                        if related_id in existing_set
                    ]
                    if related_rows:
                        await conn.executemany(
                            """
                            INSERT INTO knowledge.discovery_edges (
                                src_id, dst_id, edge_type, response_type, weight,
                                created_at, created_by, metadata
                            ) VALUES ($1, $2, 'related', NULL, 1.0, $3, $4, NULL)
                            ON CONFLICT (src_id, dst_id, edge_type) DO NOTHING
                            """,
                            related_rows,
                        )

            async def _run_write() -> None:
                if must_be_new:
                    # RETURNING yields no row when ON CONFLICT DO NOTHING skipped
                    # the insert, which makes the collision check atomic with
                    # the write.
                    if await conn.fetchval(insert_only_sql, *args) is None:
                        raise DiscoveryIdCollision(discovery.id)
                else:
                    await conn.execute(upsert_sql, *args)
                await _sync_tags_and_edges()

            async with conn.transaction():
                if actor:
                    await set_notice_actor(conn, actor)
                await _run_write()

    async def kg_query(
        self,
        agent_id: Optional[str] = None,
        tags: Optional[List[str]] = None,
        type: Optional[str] = None,
        severity: Optional[str] = None,
        status: Optional[str] = None,
        created_after: Optional[datetime] = None,
        limit: int = 50,
        exclude_archived: bool = False,
        exclude_cold: bool = False,
        created_before: Optional[datetime] = None,
    ) -> List[Dict[str, Any]]:
        """Query discoveries with filters, newest first.

        ``created_after`` / ``created_before`` are exclusive bounds on
        ``created_at`` and must be timezone-aware datetimes: the column is
        TIMESTAMPTZ and asyncpg will not coerce an ISO string.
        """
        async with self.acquire() as conn:
            conditions = []
            params = []
            param_idx = 1

            if agent_id:
                conditions.append(f"agent_id = ${param_idx}")
                params.append(agent_id)
                param_idx += 1
            if type:
                conditions.append(f"type = ${param_idx}")
                params.append(type)
                param_idx += 1
            if severity:
                conditions.append(f"severity = ${param_idx}")
                params.append(severity)
                param_idx += 1
            if status:
                conditions.append(f"status = ${param_idx}")
                params.append(status)
                param_idx += 1
            if tags:
                from src.knowledge_graph import normalize_tags
                conditions.append(f"tags && ${param_idx}")
                params.append(normalize_tags(tags))
                param_idx += 1
            if created_after:
                conditions.append(f"created_at > ${param_idx}")
                params.append(created_after)
                param_idx += 1
            if created_before:
                conditions.append(f"created_at < ${param_idx}")
                params.append(created_before)
                param_idx += 1
            if exclude_archived and not status:
                conditions.append("status IS DISTINCT FROM 'archived'")
            if exclude_cold and not status:
                conditions.append("status IS DISTINCT FROM 'cold'")

            where_clause = " AND ".join(conditions) if conditions else "1=1"
            params.append(limit)

            rows = await conn.fetch(f"""
                SELECT * FROM knowledge.discoveries
                WHERE {where_clause}
                ORDER BY created_at DESC
                LIMIT ${param_idx}
            """, *params)

            results = [self._row_to_discovery_dict(row) for row in rows]

            if results:
                ids = [r["id"] for r in results]
                backlink_rows = await conn.fetch("""
                    SELECT response_to_id, id FROM knowledge.discoveries
                    WHERE response_to_id = ANY($1)
                    ORDER BY created_at
                """, ids)
                backlinks_map: Dict[str, List[str]] = {}
                for br in backlink_rows:
                    backlinks_map.setdefault(br["response_to_id"], []).append(br["id"])
                for r in results:
                    if r["id"] in backlinks_map:
                        r["responses_from"] = backlinks_map[r["id"]]

            return results

    async def kg_full_text_search(
        self,
        query: str,
        limit: int = 20,
        operator: str = "AND",
        tags: Optional[List[str]] = None,
        order_by: str = "rank",
        created_after: Optional[datetime] = None,
        created_before: Optional[datetime] = None,
        filters: Optional[Dict[str, Any]] = None,
        before: Optional[tuple] = None,
    ) -> List[Dict[str, Any]]:
        """Full-text search using PostgreSQL tsvector.

        Multi-term queries default to AND (all terms must match) — switched
        from OR-default in #165 because OR drowned paraphrased queries in
        common-token noise. Callers wanting recall over precision pass
        operator="OR", typically as an automatic fallback after AND returns
        zero hits (the high-level handler handles that loop). Quoted phrases
        and explicit AND/OR/NOT in the query are preserved as-is.
        """
        # Use ts_rank_cd (cover density) — considers term proximity and is
        # generally better than vanilla ts_rank on short structured docs.
        #
        # Normalization flag 32 maps the raw rank to rank/(rank+1), i.e. [0, 1).
        # Raw ts_rank_cd on this corpus runs 0.2 .. 33.4 (p50 1.2), which is a
        # different scale from the semantic path's blended [0, 1] similarity —
        # so a consumer applying one relevance floor to both would either pass
        # everything or would have to know which producer it was reading. The
        # bounded form makes the two comparable. Ordering is unaffected:
        # rank/(rank+1) is monotonic in rank.
        ts_query = _apply_operator(query, operator=operator)
        # The tag predicate has to sit inside the ranked query: filtering the
        # top-N afterwards drops every tagged row that ranked below N.
        #
        # order_by="created_at" keeps the tsquery as the membership test and
        # orders the matches newest first. It has to be done here, not by
        # re-sorting a rank-ordered page: a match written a minute ago that
        # ranks below the page limit would never reach the caller. The date
        # window sits inside the query for the same reason as the tag clause.
        if order_by not in ("rank", "created_at"):
            raise ValueError(f"order_by must be 'rank' or 'created_at', not {order_by!r}")
        params: List[Any] = [ts_query]
        clauses = []
        if tags:
            from src.knowledge_graph import normalize_tags
            params.append(normalize_tags(tags))
            clauses.append(f"AND tags && ${len(params)}")
        if created_after:
            params.append(created_after)
            clauses.append(f"AND created_at > ${len(params)}")
        if created_before:
            params.append(created_before)
            clauses.append(f"AND created_at < ${len(params)}")
        # Row filters the caller would otherwise apply after the LIMIT. Under
        # created_at order a burst of newer archived (or wrong-type) matches
        # would fill the page and leave nothing to return, so newest-first
        # reads send them here. Keys: agent_id, type, severity, status,
        # exclude_archived, exclude_cold.
        filters = filters or {}
        for column in ("agent_id", "type", "severity", "status"):
            value = filters.get(column)
            if value:
                params.append(value)
                clauses.append(f"AND {column} = ${len(params)}")
        if not filters.get("status"):
            if filters.get("exclude_archived"):
                clauses.append("AND status IS DISTINCT FROM 'archived'")
            if filters.get("exclude_cold"):
                clauses.append("AND status IS DISTINCT FROM 'cold'")
        if before is not None:
            # Keyset cursor for newest-first continuation: (created_at, id) of
            # the oldest row already read. The pair, not created_at alone, so
            # rows sharing that timestamp are not skipped.
            params.append(before[0])
            params.append(before[1])
            clauses.append(f"AND (created_at, id) < (${len(params) - 1}, ${len(params)})")
        filter_clause = " ".join(clauses)
        order_clause = (
            "created_at DESC, id DESC"
            if order_by == "created_at"
            else "rank DESC, created_at DESC"
        )
        params.append(limit)
        async with self.acquire() as conn:
            rows = await conn.fetch(f"""
                SELECT *, ts_rank_cd(search_vector, websearch_to_tsquery('english', $1), 32) as rank
                FROM knowledge.discoveries
                WHERE search_vector @@ websearch_to_tsquery('english', $1)
                  {filter_clause}
                ORDER BY {order_clause}
                LIMIT ${len(params)}
            """, *params)

            return [self._row_to_discovery_dict(row) for row in rows]

    async def kg_find_similar(
        self,
        discovery_id: str,
        limit: int = 10,
    ) -> List[Dict[str, Any]]:
        """Find similar discoveries by tag overlap."""
        async with self.acquire() as conn:
            source_row = await conn.fetchrow(
                "SELECT tags FROM knowledge.discoveries WHERE id = $1",
                discovery_id
            )
            if not source_row or not source_row['tags']:
                return []

            source_tags = source_row['tags']

        return await self.kg_find_similar_by_tags(
            source_tags,
            exclude_id=discovery_id,
            limit=limit,
        )

    async def kg_find_similar_by_tags(
        self,
        tags: List[str],
        *,
        exclude_id: Optional[str] = None,
        limit: int = 10,
    ) -> List[Dict[str, Any]]:
        """Find canonical SQL rows ranked by overlap with an arbitrary tag set.

        Unlike ``kg_find_similar()``, this accepts tags for a discovery that
        has not been stored yet. The AGE backend uses it while preparing new
        discoveries, so similarity cannot inherit drift from derived TAGGED
        relationships.
        """
        from src.knowledge_graph import normalize_tags

        normalized = normalize_tags(tags)
        if not normalized:
            return []

        async with self.acquire() as conn:
            rows = await conn.fetch("""
                SELECT d.*,
                       cardinality(ARRAY(SELECT unnest(d.tags) INTERSECT SELECT unnest($1::text[]))) as overlap
                FROM knowledge.discoveries d
                WHERE ($2::text IS NULL OR d.id != $2)
                  AND d.tags && $1::text[]
                ORDER BY overlap DESC, created_at DESC
                LIMIT $3
            """, normalized, exclude_id, limit)

            return [self._row_to_discovery_dict(row) for row in rows]

    async def kg_topic_candidates(
        self,
        min_members: int = 3,
        limit: int = 20,
        exclude_types: Optional[List[str]] = None,
        exclude_tags: Optional[List[str]] = None,
        exclude_tag_prefixes: Optional[List[str]] = None,
    ) -> List[Dict[str, Any]]:
        """Topics (normalized tags) dense enough to be worth rolling up.

        Powers the on-demand synthesis pass (Issue #1): returns each tag that
        appears on at least ``min_members`` non-archived discoveries, most active
        first. ``exclude_types`` drops rows whose ``type`` is in the list — the
        synthesis pass passes its own rollup type so rollups never become members
        of a future rollup (no feedback loop). Read-only aggregate; no writes.
        """
        excluded = exclude_types or []
        excluded_tags = exclude_tags or []
        excluded_prefixes = exclude_tag_prefixes or []
        async with self.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT tag AS topic,
                       COUNT(*) AS member_count,
                       COUNT(*) FILTER (WHERE status = 'open') AS open_count
                FROM knowledge.discoveries d, unnest(d.tags) AS tag
                WHERE d.status <> 'archived'
                  AND ($3::text[] IS NULL OR d.type <> ALL($3::text[]))
                  AND (cardinality($4::text[]) = 0 OR NOT (tag = ANY($4::text[])))
                  AND (
                    cardinality($5::text[]) = 0
                    OR NOT EXISTS (
                      SELECT 1
                      FROM unnest($5::text[]) AS blocked(prefix)
                      WHERE tag LIKE blocked.prefix || '%'
                    )
                  )
                GROUP BY tag
                HAVING COUNT(*) >= $1
                ORDER BY member_count DESC, tag ASC
                LIMIT $2
                """,
                min_members,
                limit,
                excluded or None,
                excluded_tags,
                excluded_prefixes,
            )
            return [
                {
                    "topic": r["topic"],
                    "member_count": r["member_count"],
                    "open_count": r["open_count"],
                }
                for r in rows
            ]

    async def _fetch_discovery_dict(
        self,
        conn,
        discovery_id: str,
        *,
        for_update: bool = False,
    ) -> Optional[Dict[str, Any]]:
        """Fetch one discovery row as a dict (optionally locked FOR UPDATE) with backlinks."""
        lock_clause = " FOR UPDATE" if for_update else ""
        row = await conn.fetchrow(
            f"SELECT * FROM knowledge.discoveries WHERE id = $1{lock_clause}",
            discovery_id,
        )
        if not row:
            return None

        d = self._row_to_discovery_dict(row)
        backlinks = await conn.fetch(
            """
            SELECT id FROM knowledge.discoveries
            WHERE response_to_id = $1
            ORDER BY created_at
            """,
            discovery_id,
        )
        if backlinks:
            d["responses_from"] = [r["id"] for r in backlinks]
        return d

    async def kg_get_discovery(self, discovery_id: str) -> Optional[Dict[str, Any]]:
        """Get a single discovery by ID, including backlinks."""
        async with self.acquire() as conn:
            return await self._fetch_discovery_dict(conn, discovery_id, for_update=False)

    async def kg_get_discovery_for_update(
        self,
        conn,
        discovery_id: str,
    ) -> Optional[Dict[str, Any]]:
        """Get and row-lock a discovery inside an existing transaction."""
        return await self._fetch_discovery_dict(conn, discovery_id, for_update=True)

    async def kg_lock_discovery_in_tx(
        self,
        conn,
        discovery_id: str,
    ) -> Optional[str]:
        """Acquire the SQL row lock for ``discovery_id`` inside ``conn``'s transaction."""
        return await conn.fetchval(
            "SELECT id FROM knowledge.discoveries WHERE id = $1 FOR UPDATE",
            discovery_id,
        )

    async def kg_get_supersedes_sources_in_tx(
        self,
        conn,
        dst_id: str,
    ) -> List[str]:
        """Return incoming replacement IDs for ``dst_id`` inside an existing transaction."""
        rows = await conn.fetch(
            """
            SELECT src_id
            FROM knowledge.discovery_edges
            WHERE dst_id = $1 AND edge_type = 'supersedes'
            ORDER BY created_at ASC, src_id ASC
            """,
            dst_id,
        )
        return [r["src_id"] for r in rows if r.get("src_id")]

    async def kg_get_discoveries_by_ids(
        self, discovery_ids: List[str]
    ) -> Dict[str, Dict[str, Any]]:
        """Batch variant of kg_get_discovery: fetch many discoveries in ONE query.

        Returns an id -> discovery-dict map. Unlike the singular path this omits
        the per-row backlinks (``responses_from``) — search/ranking callers don't
        read them, and the whole point of the batch is to avoid the per-id round
        trips that the in-handler anyio<->asyncpg amplification turns into a
        multi-second N+1 (see "Substrate Tax" in CLAUDE.md).
        """
        if not discovery_ids:
            return {}
        async with self.acquire() as conn:
            rows = await conn.fetch(
                "SELECT * FROM knowledge.discoveries WHERE id = ANY($1::text[])",
                discovery_ids,
            )
        return {row["id"]: self._row_to_discovery_dict(row) for row in rows}

    async def kg_tag_stats(
        self,
        including_cold: bool = False,
        epoch: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Count unique tags and tag assignments from canonical SQL rows.

        AGE Tag vertices and TAGGED edges are a projection that can lag behind
        ``knowledge.discoveries.tags``. Stats surfaces use this query so a
        missing graph backfill cannot silently under-report tag usage.
        """
        clauses = [
            "expanded.tag IS NOT NULL",
            "expanded.tag != ''",
        ]
        params: list[Any] = []
        if epoch is not None:
            params.append(epoch)
            clauses.append(f"d.epoch = ${len(params)}")
        if not including_cold:
            clauses.append("d.status != 'cold'")
        where_sql = " WHERE " + " AND ".join(clauses)

        async with self.acquire() as conn:
            rows = await conn.fetch(
                f"""
                SELECT expanded.tag AS tag, COUNT(*) AS count
                FROM knowledge.discoveries AS d
                CROSS JOIN LATERAL unnest(
                    COALESCE(d.tags, ARRAY[]::text[])
                ) AS expanded(tag)
                {where_sql}
                GROUP BY expanded.tag
                ORDER BY count DESC, tag ASC
                """,
                *params,
            )

        by_tag = {str(row["tag"]): int(row["count"]) for row in rows}
        return {
            "by_tag": by_tag,
            "total_tags": len(by_tag),
            "total_tag_assignments": sum(by_tag.values()),
        }

    async def kg_get_response_chain(
        self,
        discovery_id: str,
        *,
        max_depth: int = 10,
        limit: int = 100,
        offset: int = 0,
        conn: Any = None,
    ) -> tuple[bool, List[Dict[str, Any]]]:
        """Traverse replies pointing to ``discovery_id`` via ``response_to_id``.

        Returns ``(root_exists, rows)`` ordered by ``(depth ASC, id ASC)`` with
        cycle protection (``NOT (child.id = ANY(c.path))``) and shortest-depth
        deduplication. Returning ``root_exists`` lets callers distinguish an
        empty later page (``offset >= total``) from a missing SQL root without
        falling back to an expensive AGE graph walk.
        """
        max_depth = max(1, min(int(max_depth), 32))
        limit = max(1, min(int(limit), 201))
        offset = max(0, min(int(offset), 10_000))

        async def _query(active_conn) -> tuple[bool, List[Dict[str, Any]]]:
            rows = await active_conn.fetch(
                """
                WITH RECURSIVE chain AS (
                    SELECT d.id, 0 AS depth, ARRAY[d.id] AS path
                    FROM knowledge.discoveries d
                    WHERE d.id = $1
                    UNION ALL
                    SELECT child.id, c.depth + 1, c.path || child.id
                    FROM knowledge.discoveries child
                    JOIN chain c ON child.response_to_id = c.id
                    WHERE c.depth < $2
                      AND NOT (child.id = ANY(c.path))
                ),
                dedup AS (
                    SELECT id, MIN(depth) AS depth
                    FROM chain
                    GROUP BY id
                    ORDER BY MIN(depth) ASC, id ASC
                    OFFSET $3
                    LIMIT $4
                )
                SELECT d.*, dedup.depth AS _chain_depth
                FROM dedup
                JOIN knowledge.discoveries d ON d.id = dedup.id
                ORDER BY dedup.depth ASC, d.id ASC
                """,
                discovery_id,
                max_depth,
                offset,
                limit,
            )
            if rows:
                results = []
                for row in rows:
                    item = self._row_to_discovery_dict(row)
                    item.pop("_chain_depth", None)
                    results.append(item)
                ids = [r["id"] for r in results]
                backlink_rows = await active_conn.fetch(
                    """
                    SELECT response_to_id, id FROM knowledge.discoveries
                    WHERE response_to_id = ANY($1::text[])
                    ORDER BY created_at
                    """,
                    ids,
                )
                backlinks_map: Dict[str, List[str]] = {}
                for br in backlink_rows:
                    backlinks_map.setdefault(br["response_to_id"], []).append(br["id"])
                for r in results:
                    if r["id"] in backlinks_map:
                        r["responses_from"] = backlinks_map[r["id"]]
                return True, results

            if offset == 0:
                return False, []
            exists = bool(
                await active_conn.fetchval(
                    "SELECT EXISTS(SELECT 1 FROM knowledge.discoveries WHERE id = $1)",
                    discovery_id,
                )
            )
            return exists, []

        if conn is not None:
            return await _query(conn)
        async with self.acquire() as acquired:
            async with acquired.transaction():
                await acquired.execute("SET LOCAL statement_timeout = '2000ms'")
                return await _query(acquired)

    async def kg_stats(self, including_cold: bool = False) -> Dict[str, Any]:
        """Discovery-level aggregates straight from knowledge.discoveries.

        Source-of-truth counts used by the AGE backend as a fallback when its
        graph holds no Discovery vertices for rows that exist in SQL. No epoch
        filter — mirrors the AGE backend's "all epochs" stats semantics.
        ``including_cold=False`` excludes deep-archive ('cold') rows so the
        totals match the AGE-derived response they substitute for.
        """
        cold_clause = "" if including_cold else " WHERE status != 'cold'"
        async with self.acquire() as conn:
            total = await conn.fetchval(
                f"SELECT COUNT(*) FROM knowledge.discoveries{cold_clause}"
            ) or 0
            by_agent_rows = await conn.fetch(
                f"SELECT agent_id, COUNT(*) AS count "
                f"FROM knowledge.discoveries{cold_clause} GROUP BY agent_id "
                f"ORDER BY count DESC, agent_id ASC"
            )
            by_type_rows = await conn.fetch(
                f"SELECT type, COUNT(*) AS count "
                f"FROM knowledge.discoveries{cold_clause} GROUP BY type "
                f"ORDER BY count DESC, type ASC"
            )
            by_status_rows = await conn.fetch(
                f"SELECT status, COUNT(*) AS count "
                f"FROM knowledge.discoveries{cold_clause} GROUP BY status "
                f"ORDER BY count DESC, status ASC"
            )
        tag_stats = await self.kg_tag_stats(including_cold=including_cold)
        by_agent = {r["agent_id"]: r["count"] for r in by_agent_rows}
        return {
            "total_discoveries": int(total),
            "by_agent": by_agent,
            "by_type": {r["type"]: r["count"] for r in by_type_rows},
            "by_status": {r["status"]: r["count"] for r in by_status_rows},
            "by_tag": tag_stats["by_tag"],
            "total_edges": 0,
            "total_tags": tag_stats["total_tags"],
            "total_tag_assignments": tag_stats["total_tag_assignments"],
            "total_agents": len(by_agent),
        }

    async def kg_all_discovery_ids(self, limit: Optional[int] = None) -> List[str]:
        """Return discovery ids from knowledge.discoveries, most recent first.

        Used by the AGE backend's graph backfill to diff the SQL source-of-truth
        against the AGE Discovery vertices and find rows missing a graph node.
        """
        query = "SELECT id FROM knowledge.discoveries ORDER BY created_at DESC"
        params: list = []
        if limit is not None:
            params.append(limit)
            query += f" LIMIT ${len(params)}"
        async with self.acquire() as conn:
            rows = await conn.fetch(query, *params)
        return [r["id"] for r in rows]

    async def kg_all_discovery_tags(
        self,
        limit: Optional[int] = None,
    ) -> Dict[str, List[str]]:
        """Return canonical tags keyed by discovery id, most recent first.

        The AGE projection repair needs the empty-tag rows too: an empty list
        is what proves that every existing TAGGED edge for that discovery is
        stale and must be removed.
        """
        query = (
            "SELECT id, tags FROM knowledge.discoveries "
            "ORDER BY created_at DESC"
        )
        params: list[Any] = []
        if limit is not None:
            params.append(limit)
            query += f" LIMIT ${len(params)}"
        async with self.acquire() as conn:
            rows = await conn.fetch(query, *params)
        return {
            str(row["id"]): list(row["tags"] or [])
            for row in rows
        }

    async def kg_update_status(
        self,
        discovery_id: str,
        status: str,
        resolved_at: Optional[str] = None,
    ) -> bool:
        """Update discovery status.

        A reopening status (open, disputed) clears closure_class and
        closure_evidence, as every other update path does
        (apply_closure_reopen_rule); otherwise the reopen would violate
        discoveries_closure_class_requires_closed on a classified row.
        """
        from src.knowledge_graph import CLOSURE_CLASS_CLEARING_STATUSES

        clear_pair = (
            ", closure_class = NULL, closure_evidence = NULL"
            if status in CLOSURE_CLASS_CLEARING_STATUSES
            else ""
        )
        from src.knowledge_notices import proven_recipient, set_notice_actor

        actor = proven_recipient()
        async with self.acquire() as conn:
            async def _run_status_update() -> str:
                if resolved_at:
                    return await conn.execute(f"""
                        UPDATE knowledge.discoveries
                        SET status = $1, resolved_at = $2, updated_at = now(){clear_pair}
                        WHERE id = $3
                    """, status, resolved_at, discovery_id)
                return await conn.execute(f"""
                    UPDATE knowledge.discoveries
                    SET status = $1, updated_at = now(){clear_pair}
                    WHERE id = $2
                """, status, discovery_id)

            async def _retire_supersedes_on_reopen() -> None:
                await conn.execute(
                    """
                    UPDATE knowledge.discovery_edges
                    SET metadata = COALESCE(metadata, '{}'::jsonb) || jsonb_build_object(
                        'inactive_on_reopen', true,
                        'reopened_at', now()::text,
                        'reopened_by', COALESCE($2::text, 'unknown')
                    )
                    WHERE dst_id = $1
                      AND edge_type = 'supersedes'
                      AND NOT COALESCE((metadata->>'inactive_on_reopen')::boolean, false)
                    """,
                    discovery_id,
                    actor,
                )

            if actor or status == "open":
                if hasattr(conn, "transaction"):
                    async with conn.transaction():
                        if status == "open":
                            await acquire_supersedes_advisory_lock(conn)
                        if actor:
                            await set_notice_actor(conn, actor)
                        result = await _run_status_update()
                        if status == "open" and "UPDATE 1" in result:
                            await _retire_supersedes_on_reopen()
                else:
                    result = await _run_status_update()
                    if status == "open" and "UPDATE 1" in result:
                        await _retire_supersedes_on_reopen()
            else:
                result = await _run_status_update()
            return "UPDATE 1" in result

    def _row_to_discovery_dict(self, row) -> Dict[str, Any]:
        """Convert a database row to discovery dict."""
        d = dict(row)
        for ts_field in ['created_at', 'updated_at', 'resolved_at', 'archived_at']:
            if d.get(ts_field) and hasattr(d[ts_field], 'isoformat'):
                d[ts_field] = d[ts_field].isoformat()
        if 'created_at' in d:
            d['timestamp'] = d['created_at']
        if d.get('provenance') and isinstance(d['provenance'], str):
            d['provenance'] = json.loads(d['provenance'])
        if d.get('provenance_chain') and isinstance(d['provenance_chain'], str):
            d['provenance_chain'] = json.loads(d['provenance_chain'])
        if d.get('closure_evidence') and isinstance(d['closure_evidence'], str):
            from src.knowledge_graph import closure_evidence_from_stored
            d['closure_evidence'] = closure_evidence_from_stored(d['closure_evidence'])
        d.pop('search_vector', None)
        # 'rank' is deliberately NOT popped. Only kg_full_text_search's SQL
        # emits it (no other caller's SELECT produces the column), and both
        # storage backends read it off these dicts to set node.relevance —
        # the pop that used to live here is what made the #1759 rank-carry
        # inert in production while every mocked test stayed green.
        d.pop('overlap', None)
        return d

    async def kg_get_backlinks_by_ids(
        self,
        discovery_ids: List[str],
    ) -> Dict[str, List[str]]:
        """Map each discovery id to reply ids whose ``response_to_id`` points to it."""
        if not discovery_ids:
            return {}
        async with self.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT response_to_id, id
                FROM knowledge.discoveries
                WHERE response_to_id = ANY($1::text[])
                ORDER BY created_at ASC, id ASC
                """,
                discovery_ids,
            )
        out: Dict[str, List[str]] = {}
        for row in rows:
            parent_id = row["response_to_id"]
            reply_id = row["id"]
            if parent_id and reply_id:
                out.setdefault(parent_id, []).append(reply_id)
        return out

    async def _insert_supersedes_edge_in_tx(
        self,
        conn,
        new_id: str,
        old_id: str,
        created_by: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Validate endpoints + acyclicity and insert ``new_id -> old_id`` supersedes edge."""
        if not new_id or not old_id:
            return {"success": False, "error": "Both new_id and old_id are required"}
        if new_id == old_id:
            return {"success": False, "error": "A discovery cannot supersede itself"}

        # Serialize supersession cycle checks + inserts across concurrent writers
        # so two competing A->B and B->A requests cannot both pass the CTE check.
        await acquire_supersedes_advisory_lock(conn)

        rows = await conn.fetch(
            "SELECT id, agent_id FROM knowledge.discoveries WHERE id = ANY($1::text[])",
            [new_id, old_id],
        )
        found = {r["id"]: r["agent_id"] for r in rows}
        for did, label in ((new_id, "new"), (old_id, "old")):
            if did not in found:
                return {"success": False, "error": f"{label.title()} discovery '{did}' not found"}

        has_cycle = await conn.fetchval(
            """
            WITH RECURSIVE chain(id) AS (
                SELECT dst_id FROM knowledge.discovery_edges
                WHERE src_id = $1
                  AND edge_type = 'supersedes'
                  AND NOT COALESCE((metadata->>'inactive_on_reopen')::boolean, false)
                UNION
                SELECT e.dst_id FROM knowledge.discovery_edges e
                JOIN chain c ON e.src_id = c.id
                WHERE e.edge_type = 'supersedes'
                  AND NOT COALESCE((e.metadata->>'inactive_on_reopen')::boolean, false)
            )
            SELECT 1 FROM chain WHERE id = $2 LIMIT 1
            """,
            old_id,
            new_id,
        )
        if has_cycle:
            return {
                "success": False,
                "error": f"Supersession cycle rejected: '{old_id}' already supersedes '{new_id}'",
            }

        await conn.execute(
            """
            INSERT INTO knowledge.discovery_edges (
                src_id, dst_id, edge_type, response_type, weight, created_by
            ) VALUES ($1, $2, 'supersedes', 'supersedes', 1.0, $3)
            ON CONFLICT (src_id, dst_id, edge_type) DO UPDATE
            SET metadata = COALESCE(knowledge.discovery_edges.metadata, '{}'::jsonb) - 'inactive_on_reopen',
                created_by = COALESCE(EXCLUDED.created_by, knowledge.discovery_edges.created_by)
            WHERE COALESCE((knowledge.discovery_edges.metadata->>'inactive_on_reopen')::boolean, false)
            """,
            new_id,
            old_id,
            created_by or found.get(new_id),
        )
        return {
            "success": True,
            "new_id": new_id,
            "old_id": old_id,
            "message": f"'{new_id[:30]}...' now supersedes '{old_id[:30]}...'",
        }

    async def kg_add_supersedes_edge(
        self,
        new_id: str,
        old_id: str,
        created_by: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Durably record ``new_id -> old_id`` supersession in ``knowledge.discovery_edges``."""
        if not new_id or not old_id:
            return {"success": False, "error": "Both new_id and old_id are required"}
        if new_id == old_id:
            return {"success": False, "error": "A discovery cannot supersede itself"}

        async with self.acquire() as conn:
            async with conn.transaction():
                return await self._insert_supersedes_edge_in_tx(
                    conn, new_id, old_id, created_by=created_by
                )

    async def kg_supersede_with_status(
        self,
        new_id: str,
        old_id: str,
        *,
        status_updates: Dict[str, Any],
        actor: Optional[str] = None,
        created_by: Optional[str] = None,
        resolve_updates: Optional[
            Callable[[Optional[Dict[str, Any]]], tuple[Dict[str, Any], Optional[str]]]
        ] = None,
        after_sql_in_tx: Optional[Callable[[Any, Dict[str, Any]], Awaitable[Optional[bool]]]] = None,
    ) -> Dict[str, Any]:
        """Atomically record ``new_id -> old_id`` supersession edge and flip ``old_id`` status in one SQL txn."""
        if not new_id or not old_id:
            return {"success": False, "error": "Both new_id and old_id are required"}
        if new_id == old_id:
            return {"success": False, "error": "A discovery cannot supersede itself"}

        async with self.acquire() as conn:
            async with conn.transaction():
                edge_res = await self._insert_supersedes_edge_in_tx(
                    conn, new_id, old_id, created_by=created_by
                )
                if not edge_res.get("success"):
                    return edge_res

                effective_updates = dict(status_updates)
                notes_problem: Optional[str] = None
                if resolve_updates is not None:
                    locked_old = await self.kg_get_discovery_for_update(conn, old_id)
                    resolved_dict, notes_problem = resolve_updates(locked_old)
                    effective_updates = dict(resolved_dict)

                set_parts: List[str] = []
                params: List[Any] = [old_id]
                for key in ("status", "details", "closure_class"):
                    if key in effective_updates:
                        params.append(effective_updates[key])
                        set_parts.append(f"{key} = ${len(params)}")
                if "provenance" in effective_updates:
                    prov_val = effective_updates["provenance"]
                    params.append(json.dumps(prov_val) if prov_val is not None else None)
                    set_parts.append(f"provenance = ${len(params)}::jsonb")
                if "updated_at" in effective_updates:
                    val = effective_updates["updated_at"]
                    if isinstance(val, str):
                        val = datetime.fromisoformat(val.replace("Z", "+00:00"))
                    params.append(val)
                    set_parts.append(f"updated_at = ${len(params)}")
                else:
                    set_parts.append("updated_at = now()")

                status_flipped = False
                canonical_row: Dict[str, Any] = {}
                if set_parts:
                    if actor:
                        from src.knowledge_notices import set_notice_actor

                        await set_notice_actor(conn, actor)
                    row = await conn.fetchrow(
                        f"UPDATE knowledge.discoveries SET {', '.join(set_parts)} "
                        "WHERE id = $1 RETURNING id, status, resolved_at, updated_at, severity, type, summary, details, tags, closure_class, closure_evidence, provenance",
                        *params,
                    )
                    if row is not None:
                        status_flipped = True
                        canonical_row = self._row_to_discovery_dict(row)

                if after_sql_in_tx is not None and status_flipped:
                    mirrored = await after_sql_in_tx(conn, canonical_row)
                    if mirrored is False:
                        await self.kg_mark_age_mirror_pending_in_tx(conn, new_id, old_id)
                    elif mirrored is True:
                        await self.kg_clear_pending_age_mirror_in_tx(conn, old_id)

        out: Dict[str, Any] = {
            **edge_res,
            "status_flipped": status_flipped,
            "details_updated": bool(status_flipped and "details" in effective_updates),
        }
        if notes_problem is not None:
            out["notes_problem"] = notes_problem
        return out

    async def kg_resolve_supersession(
        self,
        discovery_ids: List[str],
    ) -> Dict[str, Dict[str, Any]]:
        """Resolve supersession chains to active terminal leaves with conflict/dead-end metadata.

        Fetches the reachable active ``supersedes`` subgraph via a single-column
        ``WITH RECURSIVE reach(node_id)`` CTE (``UNION``-deduplicated so every
        reachable vertex and edge is scanned once in ``O(V_sub + E_sub)`` SQL
        work, avoiding quadratic reachability pairs on long chains or layered
        diamonds), then runs reverse-Kahn sink peeling in Python (``O(V_sub +
        E_sub)``) to detect cycle-reaching nodes without path blowup. Orders
        active replacements newest-first with a deterministic ``(node_ts,
        edge_ts, id)`` tie-breaker.
        """
        if not discovery_ids:
            return {}
        from collections import deque

        async with self.acquire() as conn:
            rows = await conn.fetch(
                """
                WITH RECURSIVE reach(node_id) AS (
                    SELECT unnest($1::text[])
                    UNION
                    SELECT e.src_id
                    FROM reach r
                    JOIN knowledge.discovery_edges e
                      ON e.dst_id = r.node_id
                     AND e.edge_type = 'supersedes'
                     AND NOT COALESCE((e.metadata->>'inactive_on_reopen')::boolean, false)
                )
                SELECT
                    e.dst_id AS u,
                    e.src_id AS v,
                    e.created_at AS edge_created_at,
                    d.id AS node_exists,
                    COALESCE(d.status, 'open') AS status,
                    d.closure_class AS closure_class,
                    d.created_at AS node_created_at
                FROM reach r
                JOIN knowledge.discovery_edges e
                  ON e.dst_id = r.node_id
                 AND e.edge_type = 'supersedes'
                 AND NOT COALESCE((e.metadata->>'inactive_on_reopen')::boolean, false)
                LEFT JOIN knowledge.discoveries d
                  ON d.id = e.src_id
                """,
                discovery_ids,
            )

        if not rows:
            return {}

        def _ts_key(val: Any) -> str:
            if val is None:
                return ""
            return val.isoformat() if hasattr(val, "isoformat") else str(val)

        out_adj: Dict[str, set[str]] = {}
        rev_adj: Dict[str, set[str]] = {}
        vertices: set[str] = set()
        node_info: Dict[str, Dict[str, Any]] = {}
        max_in_edge_ts: Dict[str, str] = {}

        for row in rows:
            u = str(row["u"]) if row["u"] else ""
            v = str(row["v"]) if row["v"] else ""
            if not u or not v:
                continue
            vertices.add(u)
            vertices.add(v)
            out_adj.setdefault(u, set()).add(v)
            rev_adj.setdefault(v, set()).add(u)
            e_ts = _ts_key(row["edge_created_at"])
            if e_ts >= max_in_edge_ts.get(v, ""):
                max_in_edge_ts[v] = e_ts
            if v not in node_info:
                node_info[v] = {
                    "node_exists": row["node_exists"],
                    "status": str(row["status"] or "open"),
                    "closure_class": str(row["closure_class"] or ""),
                    "node_ts": _ts_key(row["node_created_at"]),
                }

        # Reverse Kahn's sink peeling: `v in acyclic` iff `v` cannot reach any cycle.
        rem_out: Dict[str, int] = {x: len(out_adj.get(x, ())) for x in vertices}
        peel_q: deque[str] = deque(x for x, deg in rem_out.items() if deg == 0)
        acyclic: set[str] = set()
        while peel_q:
            sink = peel_q.popleft()
            acyclic.add(sink)
            for pred in rev_adj.get(sink, ()):
                rem_out[pred] -= 1
                if rem_out[pred] == 0:
                    peel_q.append(pred)

        invalid_classes = {"obsolete", "duplicate", "not_reproducible"}
        out: Dict[str, Dict[str, Any]] = {}
        for root in dict.fromkeys(str(d) for d in discovery_ids if d):
            direct_neighbors = out_adj.get(root)
            if not direct_neighbors:
                continue
            active_scores: Dict[str, tuple[str, str, str]] = {}
            contested_scores: Dict[str, tuple[str, str, str]] = {}
            direct_scores: Dict[str, tuple[str, str, str]] = {}
            leaf_timestamps: Dict[str, str] = {}
            truncated = root not in acyclic

            for d_curr in direct_neighbors:
                if d_curr == root:
                    truncated = True
                    continue
                d_meta = node_info.get(d_curr) or {}
                d_node_ts = d_meta.get("node_ts") or ""
                d_edge_ts = max_in_edge_ts.get(d_curr, "")
                direct_scores[d_curr] = (d_node_ts or d_edge_ts, d_edge_ts, d_curr)

            visited: set[str] = set()
            bfs: deque[str] = deque(direct_neighbors)
            while bfs:
                curr = bfs.popleft()
                if curr in visited:
                    continue
                visited.add(curr)
                if curr == root or curr not in acyclic:
                    truncated = True
                further = out_adj.get(curr)
                if further:
                    for nxt in further:
                        if nxt not in visited:
                            bfs.append(nxt)
                    continue
                meta = node_info.get(curr)
                if not meta or meta["node_exists"] is None or curr == root:
                    continue
                node_ts = meta["node_ts"]
                edge_ts = max_in_edge_ts.get(curr, "")
                score = (node_ts or edge_ts, edge_ts, curr)
                leaf_timestamps[curr] = node_ts or edge_ts
                status = meta["status"]
                closure_class = meta["closure_class"]
                if status == "disputed":
                    contested_scores[curr] = score
                elif status in ("superseded", "wont_fix") or closure_class in invalid_classes:
                    continue
                else:
                    active_scores[curr] = score

            active = [
                cid
                for cid, _sc in sorted(active_scores.items(), key=lambda kv: kv[1], reverse=True)
            ]
            contested = [
                cid
                for cid, _sc in sorted(contested_scores.items(), key=lambda kv: kv[1], reverse=True)
                if cid not in active_scores
            ]
            direct = [
                cid
                for cid, _sc in sorted(direct_scores.items(), key=lambda kv: kv[1], reverse=True)
            ]
            out[root] = {
                "active": active,
                "contested": contested,
                "direct": direct,
                "leaf_timestamps": leaf_timestamps,
                "had_edges": True,
                "truncated": truncated,
            }
        return out

    async def kg_get_superseded_by(
        self,
        discovery_ids: List[str],
    ) -> Dict[str, List[str]]:
        """Map each discovery id to active terminal replacement ids, newest first."""
        resolved = await self.kg_resolve_supersession(discovery_ids)
        return {
            did: list(info["active"])
            for did, info in resolved.items()
            if info.get("active")
        }

    async def kg_resolve_corrections(
        self,
        discovery_ids: List[str],
    ) -> Dict[str, Dict[str, Any]]:
        """Resolve direct corrections of each discovery, newest first.

        Does NOT collapse correction-of-correction reply chains (a nested
        correction may retract the first correction rather than replace the
        parent), but DOES follow ``supersedes`` edges when a correction was
        itself superseded by an updated finding. Filters out corrections closed
        with ``closure_class`` in ``('obsolete', 'duplicate', 'not_reproducible')``
        or ``status = 'wont_fix'``, separates ``disputed`` corrections into
        ``contested``, and checks stored ``target_claim_sha256`` hashes against
        the parent's current primary claim content.
        """
        if not discovery_ids:
            return {}
        from src.knowledge_graph import compute_claim_content_sha256

        async with self.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT
                    c.response_to_id,
                    c.id,
                    COALESCE(c.status, 'open') AS status,
                    c.closure_class AS closure_class,
                    c.created_at AS created_at,
                    c.provenance AS provenance,
                    EXISTS (
                        SELECT 1
                        FROM knowledge.discovery_edges e
                        WHERE e.dst_id = c.id
                          AND e.edge_type = 'supersedes'
                          AND NOT COALESCE((e.metadata->>'inactive_on_reopen')::boolean, false)
                    ) AS has_supersedes_edge,
                    p.summary AS parent_summary,
                    p.details AS parent_details,
                    p.provenance AS parent_provenance
                FROM knowledge.discoveries c
                LEFT JOIN knowledge.discoveries p ON p.id = c.response_to_id
                WHERE c.response_to_id = ANY($1::text[])
                  AND c.response_type IN ('correction', 'supersedes')
                  AND c.id <> c.response_to_id
                ORDER BY c.created_at DESC, c.id DESC
                """,
                discovery_ids,
            )

        invalid_classes = {"obsolete", "duplicate", "not_reproducible"}

        def _corr_ts(val: Any) -> str:
            if val is None:
                return ""
            return val.isoformat() if hasattr(val, "isoformat") else str(val)

        superseded_corr_ids = list(
            dict.fromkeys(
                str(r["id"])
                for r in rows
                if r.get("id")
                and bool(r.get("has_supersedes_edge"))
                and str(r.get("status") or "open") not in ("disputed", "wont_fix")
                and str(r.get("closure_class") or "") not in invalid_classes
            )
        )
        sup_map: Dict[str, Dict[str, Any]] = (
            await self.kg_resolve_supersession(superseded_corr_ids)
            if superseded_corr_ids
            else {}
        )

        def _extract_target_sha(raw_prov: Any) -> Optional[str]:
            if isinstance(raw_prov, str):
                try:
                    raw_prov = json.loads(raw_prov)
                except Exception:
                    raw_prov = None
            if isinstance(raw_prov, dict):
                val = raw_prov.get("target_claim_sha256")
                if isinstance(val, str) and val:
                    return val
            return None

        direct_target_sha_by_pair: Dict[tuple[str, str], Optional[str]] = {}
        seen_row_ids: set[str] = set()
        for row in rows:
            rid = str(row["id"]) if row.get("id") else ""
            r_target = str(row["response_to_id"]) if row.get("response_to_id") else ""
            if rid:
                seen_row_ids.add(rid)
                if r_target:
                    direct_target_sha_by_pair[(rid, r_target)] = _extract_target_sha(
                        row.get("provenance")
                    )

        missing_rep_ids = list(
            dict.fromkeys(
                str(rep_id)
                for info in sup_map.values()
                for rep_id in (info.get("active") or [])
                if rep_id and str(rep_id) not in seen_row_ids
            )
        )
        if missing_rep_ids:
            async with self.acquire() as conn:
                rep_rows = await conn.fetch(
                    """
                    SELECT id, response_to_id, provenance
                    FROM knowledge.discoveries
                    WHERE id = ANY($1::text[])
                    """,
                    missing_rep_ids,
                )
            for rr in rep_rows:
                rid = str(rr["id"]) if rr.get("id") else ""
                r_target = str(rr["response_to_id"]) if rr.get("response_to_id") else ""
                if rid and r_target:
                    direct_target_sha_by_pair[(rid, r_target)] = _extract_target_sha(
                        rr.get("provenance")
                    )

        parent_hashes: Dict[str, Optional[str]] = {}
        out: Dict[str, Dict[str, Any]] = {}

        for row in rows:
            parent_id = row["response_to_id"]
            corr_id = str(row["id"]) if row.get("id") else ""
            if not parent_id or not corr_id or corr_id == parent_id:
                continue
            bucket = out.setdefault(
                parent_id,
                {
                    "active_scores": {},
                    "contested_scores": {},
                    "active_target_shas": {},
                    "truncated": False,
                },
            )
            if parent_id not in parent_hashes:
                p_sum = row.get("parent_summary")
                p_det = row.get("parent_details")
                p_prov = row.get("parent_provenance")
                if isinstance(p_prov, str):
                    try:
                        p_prov = json.loads(p_prov)
                    except Exception:
                        p_prov = None
                parent_hashes[parent_id] = (
                    compute_claim_content_sha256(
                        p_sum,
                        p_det,
                        p_prov if isinstance(p_prov, dict) else None,
                    )
                    if (p_sum is not None or p_det is not None)
                    else None
                )

            recorded_target_sha = direct_target_sha_by_pair.get((corr_id, str(parent_id)))

            status = str(row.get("status") or "open")
            closure_class = str(row.get("closure_class") or "")
            row_ts = _corr_ts(row.get("created_at"))

            if status == "disputed":
                score = (row_ts, corr_id)
                prev = bucket["contested_scores"].get(corr_id)
                if prev is None or score > prev:
                    bucket["contested_scores"][corr_id] = score
            elif status == "wont_fix" or closure_class in invalid_classes:
                continue
            elif bool(row.get("has_supersedes_edge")):
                sup_info = sup_map.get(corr_id) or {}
                if sup_info.get("truncated"):
                    bucket["truncated"] = True
                leaf_ts_map = sup_info.get("leaf_timestamps") or {}
                for rep_id in sup_info.get("active") or []:
                    rep_str = str(rep_id)
                    if rep_str != parent_id:
                        score = (str(leaf_ts_map.get(rep_id) or row_ts), rep_str)
                        prev = bucket["active_scores"].get(rep_str)
                        if prev is None or score > prev:
                            bucket["active_scores"][rep_str] = score
                        rep_own_sha = direct_target_sha_by_pair.get((rep_str, str(parent_id)))
                        eff_sha = rep_own_sha if rep_own_sha else recorded_target_sha
                        if eff_sha and (rep_own_sha or rep_str not in bucket["active_target_shas"]):
                            bucket["active_target_shas"][rep_str] = eff_sha
                for crep_id in sup_info.get("contested") or []:
                    if crep_id != parent_id:
                        score = (str(leaf_ts_map.get(crep_id) or row_ts), str(crep_id))
                        prev = bucket["contested_scores"].get(crep_id)
                        if prev is None or score > prev:
                            bucket["contested_scores"][crep_id] = score
            elif status == "superseded":
                continue
            else:
                score = (row_ts, corr_id)
                prev = bucket["active_scores"].get(corr_id)
                if prev is None or score > prev:
                    bucket["active_scores"][corr_id] = score
                if recorded_target_sha:
                    bucket["active_target_shas"][corr_id] = recorded_target_sha

        result: Dict[str, Dict[str, Any]] = {}
        for parent_id, bucket in out.items():
            active = [
                cid
                for cid, _sc in sorted(
                    bucket["active_scores"].items(),
                    key=lambda kv: kv[1],
                    reverse=True,
                )
            ]
            contested = [
                cid
                for cid, _sc in sorted(
                    bucket["contested_scores"].items(),
                    key=lambda kv: kv[1],
                    reverse=True,
                )
                if cid not in bucket["active_scores"]
            ]
            current_sha = parent_hashes.get(parent_id)
            target_modified = False
            has_matching_hash = False
            if current_sha is not None:
                for cid in active:
                    eff_sha = bucket["active_target_shas"].get(cid)
                    if eff_sha:
                        if eff_sha != current_sha:
                            target_modified = True
                        else:
                            has_matching_hash = True
            target_state: Optional[str] = None
            if target_modified:
                target_state = "modified_since_correction"
            elif has_matching_hash:
                target_state = "unchanged"
            if active or contested or bucket["truncated"]:
                result[parent_id] = {
                    "active": active,
                    "contested": contested,
                    "target_state": target_state,
                    "truncated": bucket["truncated"],
                }
        return result

    async def kg_get_corrected_by(
        self,
        discovery_ids: List[str],
    ) -> Dict[str, List[str]]:
        """Map each discovery id to active entries stored as a correction of it, newest first."""
        resolved = await self.kg_resolve_corrections(discovery_ids)
        return {
            did: list(info["active"])
            for did, info in resolved.items()
            if info.get("active")
        }

    async def kg_list_supersedes_with_targets(self) -> List[Dict[str, Any]]:
        """List SQL supersession edges alongside canonical older-target fields."""
        async with self.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT
                    e.src_id,
                    e.dst_id,
                    e.metadata,
                    d.status,
                    d.details,
                    d.updated_at,
                    d.closure_class
                FROM knowledge.discovery_edges e
                JOIN knowledge.discoveries d ON d.id = e.dst_id
                WHERE e.edge_type = 'supersedes'
                """
            )
        out = []
        for r in rows:
            item = dict(r)
            meta = item.get("metadata")
            if isinstance(meta, str):
                try:
                    item["metadata"] = json.loads(meta)
                except Exception:
                    item["metadata"] = None
            out.append(item)
        return out

    async def kg_mark_age_mirror_pending_in_tx(
        self,
        conn,
        src_id: str,
        dst_id: str,
    ) -> None:
        """Persist shared pending-AGE-repair flag on a SQL supersedes edge."""
        await conn.execute(
            """
            UPDATE knowledge.discovery_edges
            SET metadata = COALESCE(metadata, '{}'::jsonb) || '{"age_mirror_pending": true}'::jsonb
            WHERE src_id = $1 AND dst_id = $2 AND edge_type = 'supersedes'
            """,
            src_id,
            dst_id,
        )

    async def kg_clear_pending_age_mirror_in_tx(
        self,
        conn,
        dst_id: str,
        *,
        confirmed_sources: Optional[List[str]] = None,
    ) -> None:
        """Clear pending-AGE-repair flags on SQL supersedes edges targeting ``dst_id``.

        When ``confirmed_sources`` is supplied, only clear pending flags if those
        exact sources cover every SQL ``supersedes`` edge currently targeting ``dst_id``.
        """
        if confirmed_sources is not None:
            src_list = list(confirmed_sources)
            await conn.execute(
                """
                UPDATE knowledge.discovery_edges
                SET metadata = NULLIF(metadata - 'age_mirror_pending', '{}'::jsonb)
                WHERE dst_id = $1
                  AND edge_type = 'supersedes'
                  AND metadata ? 'age_mirror_pending'
                  AND src_id = ANY($2::text[])
                  AND NOT EXISTS (
                      SELECT 1
                      FROM knowledge.discovery_edges e2
                      WHERE e2.dst_id = $1
                        AND e2.edge_type = 'supersedes'
                        AND NOT (e2.src_id = ANY($2::text[]))
                  )
                """,
                dst_id,
                src_list,
            )
            return

        await conn.execute(
            """
            UPDATE knowledge.discovery_edges
            SET metadata = NULLIF(metadata - 'age_mirror_pending', '{}'::jsonb)
            WHERE dst_id = $1 AND edge_type = 'supersedes' AND metadata ? 'age_mirror_pending'
            """,
            dst_id,
        )

    async def kg_is_age_mirror_pending(self, dst_id: str) -> bool:
        """Return whether ``dst_id`` has a SQL supersedes edge awaiting AGE repair."""
        async with self.acquire() as conn:
            return bool(
                await conn.fetchval(
                    """
                    SELECT EXISTS (
                        SELECT 1 FROM knowledge.discovery_edges
                        WHERE dst_id = $1
                          AND edge_type = 'supersedes'
                          AND COALESCE((metadata->>'age_mirror_pending')::boolean, false)
                    )
                    """,
                    dst_id,
                )
            )

    async def kg_has_any_pending_age_mirror(self) -> bool:
        """Return whether any SQL supersedes edge awaits AGE repair."""
        async with self.acquire() as conn:
            return bool(
                await conn.fetchval(
                    """
                    SELECT EXISTS (
                        SELECT 1 FROM knowledge.discovery_edges
                        WHERE edge_type = 'supersedes'
                          AND COALESCE((metadata->>'age_mirror_pending')::boolean, false)
                    )
                    """
                )
            )

    async def kg_ids_matching(
        self,
        *,
        agent_id: Optional[str] = None,
        tags: Optional[List[str]] = None,
        created_after: Optional[datetime] = None,
        created_before: Optional[datetime] = None,
        filters: Optional[Dict[str, Any]] = None,
    ) -> set[str]:
        """Ids that pass the row filters of a semantic search; any tag matches."""
        filters = filters or {}
        params: List[Any] = []
        where: List[str] = []
        for condition, value in (
            ("tags && ${}", tags),
            ("created_at > ${}", created_after),
            ("created_at < ${}", created_before),
            ("agent_id = ${}", agent_id),
            ("type = ${}", filters.get("type")),
            ("severity = ${}", filters.get("severity")),
            ("status = ${}", filters.get("status")),
        ):
            if value is not None and value != "":
                params.append(value)
                where.append(condition.format(len(params)))
        if not filters.get("status"):
            where += [
                f"status IS DISTINCT FROM '{status}'"
                for status in ("archived", "cold") if filters.get(f"exclude_{status}")
            ]
        sql = "SELECT id FROM knowledge.discoveries" + (" WHERE " + " AND ".join(where) if where else "")
        async with self.acquire() as conn:
            return {row["id"] for row in await conn.fetch(sql, *params)}

    async def kg_link_counts(self, discovery_ids: List[str]) -> List[Any]:
        """Per id: findings relating to it, replying to it and replacing it."""
        async with self.acquire() as conn:
            return await conn.fetch(
                """
                SELECT t.id,
                  (SELECT count(*) FROM knowledge.discoveries o WHERE t.id = ANY(o.related_to)) AS related,
                  (SELECT count(*) FROM knowledge.discoveries r WHERE r.response_to_id = t.id) AS responds,
                  CASE
                    WHEN COALESCE(d.status, 'open') = 'open' THEN 0
                    ELSE (SELECT count(*) FROM knowledge.discovery_edges s
                      WHERE s.dst_id = t.id
                        AND s.edge_type = 'supersedes'
                        AND NOT COALESCE((s.metadata->>'inactive_on_reopen')::boolean, false))
                  END AS superseded
                FROM unnest($1::text[]) AS t(id)
                LEFT JOIN knowledge.discoveries d ON d.id = t.id
                """,
                discovery_ids,
            )

    async def kg_text_revision(self, discovery_id: str) -> Optional[Any]:
        """A finding's text and the time of the edit that made it so, read together."""
        async with self.acquire() as conn:
            return await conn.fetchrow(
                """
                SELECT summary, details, COALESCE(updated_at, created_at) AS revision
                FROM knowledge.discoveries WHERE id = $1
                """,
                discovery_id,
            )

    async def kg_prefix_suggestions(
        self,
        prefix: str,
        limit: int = 5,
    ) -> List[str]:
        """Return discovery IDs starting with ``prefix`` (literal match, no LIKE wildcards)."""
        if not prefix:
            return []
        async with self.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT id
                FROM knowledge.discoveries
                WHERE starts_with(id, $1)
                ORDER BY id ASC
                LIMIT $2
                """,
                prefix,
                max(1, min(int(limit), 20)),
            )
        return [str(r["id"]) for r in rows if r.get("id")]

    async def kg_query_knowledge_flow(self, limit: int = 25) -> List[Dict[str, Any]]:
        """Return top directed cross-agent (builder, source, links) pairs from canonical SQL."""
        sql = """
            WITH directed_links AS (
                SELECT src_id, dst_id
                FROM knowledge.discovery_edges
                WHERE edge_type = 'related'
                UNION
                SELECT d.id AS src_id, rel AS dst_id
                FROM knowledge.discoveries d
                CROSS JOIN LATERAL unnest(COALESCE(d.related_to, ARRAY[]::text[])) AS rel
                WHERE rel IS NOT NULL AND rel <> '' AND rel <> d.id
            )
            SELECT
                src.agent_id AS builder,
                dst.agent_id AS source,
                COUNT(*)::bigint AS links
            FROM directed_links l
            JOIN knowledge.discoveries src ON src.id = l.src_id
            JOIN knowledge.discoveries dst ON dst.id = l.dst_id
            WHERE src.agent_id IS NOT NULL
              AND dst.agent_id IS NOT NULL
              AND src.agent_id <> dst.agent_id
            GROUP BY src.agent_id, dst.agent_id
            ORDER BY links DESC, src.agent_id ASC, dst.agent_id ASC
            LIMIT $1
        """
        async with self.acquire() as conn:
            rows = await conn.fetch(sql, max(1, min(int(limit), 100)))
        return [dict(r) for r in rows]

    async def kg_tags_with_discoveries(self) -> List[Dict[str, Any]]:
        """Return all (tag_name, discovery_id) pairs from canonical SQL discoveries."""
        async with self.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT expanded.tag AS tag_name, d.id AS discovery_id
                FROM knowledge.discoveries d
                CROSS JOIN LATERAL unnest(COALESCE(d.tags, ARRAY[]::text[])) AS expanded(tag)
                WHERE expanded.tag IS NOT NULL AND expanded.tag <> ''
                """
            )
        return [dict(r) for r in rows]

    async def kg_link_discoveries_sql(
        self,
        edges: List[Dict[str, str]],
        *,
        weight: float = 1.0,
        reason: Optional[str] = None,
    ) -> int:
        """Persist manual ``related`` edges and ``related_to`` array links atomically."""
        if not edges:
            return 0
        edge_meta = json.dumps({"reason": reason}) if reason else None
        async with self.acquire() as conn:
            async with conn.transaction():
                for edge in edges:
                    await conn.execute(
                        """
                        INSERT INTO knowledge.discovery_edges (
                            src_id, dst_id, edge_type, response_type, weight, metadata
                        ) VALUES ($1, $2, 'related', NULL, $3, $4::jsonb)
                        ON CONFLICT (src_id, dst_id, edge_type) DO UPDATE SET
                            weight = EXCLUDED.weight,
                            metadata = COALESCE(EXCLUDED.metadata, knowledge.discovery_edges.metadata)
                        """,
                        edge["from"],
                        edge["to"],
                        weight,
                        edge_meta,
                    )
                    await conn.execute(
                        """
                        UPDATE knowledge.discoveries
                        SET related_to = array_append(COALESCE(related_to, ARRAY[]::text[]), $2)
                        WHERE id = $1
                          AND NOT ($2 = ANY(COALESCE(related_to, ARRAY[]::text[])))
                        """,
                        edge["from"],
                        edge["to"],
                    )
        return len(edges)

    async def kg_list_concept_ids(self) -> List[str]:
        """Return all persisted concept IDs from ``knowledge.concepts``."""
        async with self.acquire() as conn:
            rows = await conn.fetch("SELECT concept_id FROM knowledge.concepts")
        return [r["concept_id"] for r in rows]

    async def kg_delete_concepts(self, concept_ids: List[str]) -> List[str]:
        """Delete stale concepts by ID (cascades membership and relation edges)."""
        if not concept_ids:
            return []
        async with self.acquire() as conn:
            rows = await conn.fetch(
                "DELETE FROM knowledge.concepts WHERE concept_id = ANY($1::text[]) RETURNING concept_id",
                concept_ids,
            )
        return [r["concept_id"] for r in rows]

    async def kg_upsert_concept_and_members(
        self,
        concept_id: str,
        label: str,
        source_tags: List[str],
        discovery_ids: List[str],
    ) -> int:
        """Atomically upsert one concept row and replace its membership links."""
        async with self.acquire() as conn:
            async with conn.transaction():
                await conn.execute(
                    """
                    INSERT INTO knowledge.concepts (concept_id, label, source_tags, updated_at)
                    VALUES ($1, $2, $3, now())
                    ON CONFLICT (concept_id) DO UPDATE SET
                        label = EXCLUDED.label,
                        source_tags = EXCLUDED.source_tags,
                        updated_at = now()
                    """,
                    concept_id,
                    label,
                    list(source_tags),
                )
                await conn.execute(
                    "DELETE FROM knowledge.discovery_concepts WHERE concept_id = $1",
                    concept_id,
                )
                if discovery_ids:
                    await conn.executemany(
                        """
                        INSERT INTO knowledge.discovery_concepts (discovery_id, concept_id)
                        VALUES ($1, $2)
                        ON CONFLICT (discovery_id, concept_id) DO NOTHING
                        """,
                        [(disc_id, concept_id) for disc_id in discovery_ids],
                    )
        return len(discovery_ids)

    async def kg_replace_concept_relations(
        self,
        concept_ids: List[str],
        relations: List[tuple[str, str, float]],
    ) -> int:
        """Atomically replace all pairwise concept relations for ``concept_ids``."""
        if not concept_ids:
            return 0
        async with self.acquire() as conn:
            async with conn.transaction():
                await conn.execute(
                    """
                    DELETE FROM knowledge.concept_relations
                    WHERE src_concept_id = ANY($1::text[]) OR dst_concept_id = ANY($1::text[])
                    """,
                    concept_ids,
                )
                if relations:
                    await conn.executemany(
                        """
                        INSERT INTO knowledge.concept_relations (
                            src_concept_id, dst_concept_id, strength, updated_at
                        ) VALUES ($1, $2, $3, now())
                        ON CONFLICT (src_concept_id, dst_concept_id) DO UPDATE SET
                            strength = EXCLUDED.strength,
                            updated_at = now()
                        """,
                        relations,
                    )
        return len(relations)

    async def kg_clear_concept_relations(self, concept_ids: List[str]) -> None:
        """Delete existing relations involving any of ``concept_ids``."""
        if not concept_ids:
            return
        async with self.acquire() as conn:
            await conn.execute(
                """
                DELETE FROM knowledge.concept_relations
                WHERE src_concept_id = ANY($1::text[]) OR dst_concept_id = ANY($1::text[])
                """,
                concept_ids,
            )

    async def kg_upsert_concept_relation(
        self,
        src_concept_id: str,
        dst_concept_id: str,
        strength: float,
    ) -> None:
        """Upsert a pairwise concept relation strength."""
        async with self.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO knowledge.concept_relations (
                    src_concept_id, dst_concept_id, strength, updated_at
                ) VALUES ($1, $2, $3, now())
                ON CONFLICT (src_concept_id, dst_concept_id) DO UPDATE SET
                    strength = EXCLUDED.strength,
                    updated_at = now()
                """,
                src_concept_id,
                dst_concept_id,
                strength,
            )

    async def kg_ids_needing_vector(self, model_name: str, *, after: str, limit: int) -> List[str]:
        """Ids past ``after`` without this model's vector of their current revision."""
        async with self.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT d.id
                FROM knowledge.discoveries d
                LEFT JOIN core.discovery_embeddings e ON e.discovery_id = d.id AND e.model_name = $1
                WHERE d.id > $2
                  AND (e.discovery_id IS NULL OR e.updated_at IS DISTINCT FROM COALESCE(d.updated_at, d.created_at))
                ORDER BY d.id LIMIT $3
                """,
                model_name, after, limit,
            )
        return [row["id"] for row in rows]

    async def kg_backfill_supersedes_edges(
        self,
        pairs: List[tuple[str, str]],
    ) -> int:
        """Idempotently backfill ``(new_id, old_id)`` supersession pairs into SQL."""
        cleaned = [(src, dst) for src, dst in pairs if src and dst and src != dst]
        if not cleaned:
            return 0
        all_ids = list({did for pair in cleaned for did in pair})
        async with self.acquire() as conn:
            async with conn.transaction():
                existing_rows = await conn.fetch(
                    "SELECT id, agent_id FROM knowledge.discoveries WHERE id = ANY($1::text[])",
                    all_ids,
                )
                found = {r["id"]: r["agent_id"] for r in existing_rows}
                valid = [
                    (src, dst, found[src])
                    for src, dst in cleaned
                    if src in found and dst in found
                ]
                if not valid:
                    return 0
                await conn.executemany(
                    """
                    INSERT INTO knowledge.discovery_edges (
                        src_id, dst_id, edge_type, response_type, weight, created_by
                    ) VALUES ($1, $2, 'supersedes', 'supersedes', 1.0, $3)
                    ON CONFLICT (src_id, dst_id, edge_type) DO NOTHING
                    """,
                    valid,
                )
        return len(valid)


async def count_knowledge_discoveries_by_agents(
    conn, resident_uuids: List[str], window
) -> list:
    """Count knowledge discoveries per agent_id within `window`."""
    if not resident_uuids:
        return []
    return await conn.fetch(
        """
        SELECT agent_id::text AS uuid, count(*) AS n
        FROM knowledge.discoveries
        WHERE agent_id = ANY($1::text[])
          AND created_at > now() - $2::interval
        GROUP BY agent_id
        """,
        resident_uuids,
        window,
    )


KG_DISCOVERIES_COUNT_SQL = "SELECT count(*) FROM knowledge.discoveries"


async def fetch_symptom_discoveries_for_sessions(
    conn,
    *,
    session_ids: List[str],
    min_created_at,
    max_created_at,
    symptom_regex: str,
) -> list:
    """Fetch discoveries matching `symptom_regex` authored by `session_ids` within `[min_created_at, max_created_at]`."""
    if not session_ids:
        return []
    return await conn.fetch(
        """
        SELECT
            id AS discovery_id,
            created_at,
            provenance->>'writer_session_id_at_write' AS writer_session_id
        FROM knowledge.discoveries
        WHERE created_at BETWEEN $1 AND $2
          AND provenance->>'writer_session_id_at_write' = ANY($3::text[])
          AND concat_ws(
                E'\n',
                summary,
                details,
                array_to_string(tags, ' ')
              ) ~* $4
        """,
        min_created_at,
        max_created_at,
        session_ids,
        symptom_regex,
    )


async def has_open_discovery_with_tag(
    conn,
    *,
    agent_id: str,
    tag: str,
) -> bool:
    """Return True if `agent_id` has an open discovery carrying `tag`."""
    existing = await conn.fetchval(
        """
        SELECT 1 FROM knowledge.discoveries
        WHERE agent_id = $1
          AND tags @> ARRAY[$2::text]
          AND status = 'open'
        LIMIT 1
        """,
        agent_id,
        tag,
    )
    return bool(existing)


S7_COUNTS_SQL = """
SELECT
    COUNT(*)::BIGINT AS total_discoveries,
    COUNT(*) FILTER (WHERE provenance_chain IS NOT NULL)::BIGINT
        AS provenance_chain_rows,
    COUNT(*) FILTER (
        WHERE provenance_chain @> '[{"schema":"s7.lineage_link.v1"}]'::jsonb
    )::BIGINT AS s7_lineage_link_rows,
    COUNT(*) FILTER (WHERE provenance ? 's22_context')::BIGINT
        AS s22_context_rows
FROM knowledge.discoveries
"""


KG_S22_SQL = """
SELECT
    d.id::TEXT AS entry_id,
    'knowledge_discovery' AS source,
    d.agent_id AS agent_id,
    d.created_at AS recorded_at,
    d.provenance->'s22_context' AS s22_context,
    jsonb_build_object(
        'summary', d.summary,
        'type', d.type,
        'status', d.status,
        'tags', d.tags,
        'response_to_id', d.response_to_id,
        'response_type', d.response_type
    ) AS state_json
FROM knowledge.discoveries d
WHERE d.provenance ? 's22_context'
  AND (
    $2::TEXT IS NULL
    OR COALESCE(
        d.provenance#>>'{s22_context,comparison_key}',
        d.provenance#>>'{s22_context,task_label}',
        d.provenance#>>'{s22_context,task}'
    ) = $2
  )
ORDER BY d.created_at DESC
LIMIT $1
"""


def stale_public_r1_scores_count_sql() -> str:
    """Count open public R1 score discoveries older than ``$1`` days."""
    return """
        SELECT COUNT(*)
        FROM knowledge.discoveries
        WHERE type = 'trajectory_continuity_score'
          AND status = 'open'
          AND COALESCE(updated_at, created_at) < now() - ($1::int * INTERVAL '1 day')
    """


def stale_public_r1_scores_select_sql(*, limit: Optional[int]) -> str:
    """Select a bounded preview of open public R1 score discoveries older than ``$1`` days."""
    return f"""
        SELECT id, agent_id, created_at, updated_at, status
        FROM knowledge.discoveries
        WHERE type = 'trajectory_continuity_score'
          AND status = 'open'
          AND COALESCE(updated_at, created_at) < now() - ($1::int * INTERVAL '1 day')
        ORDER BY COALESCE(updated_at, created_at)
        LIMIT {int(limit) if limit is not None else 20}
    """


def stale_public_r1_scores_ids_sql(*, limit: Optional[int]) -> str:
    """Enumerate stale public R1 score rows for archival (unbounded unless ``limit`` is set)."""
    limit_sql = f"LIMIT {int(limit)}" if limit is not None else ""
    return f"""
        SELECT id, agent_id, created_at, updated_at, status
        FROM knowledge.discoveries
        WHERE type = 'trajectory_continuity_score'
          AND status = 'open'
          AND COALESCE(updated_at, created_at) < now() - ($1::int * INTERVAL '1 day')
        ORDER BY COALESCE(updated_at, created_at)
        {limit_sql}
    """
