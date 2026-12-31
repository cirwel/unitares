#!/usr/bin/env python3
"""Report KG integrity from one read-only PostgreSQL snapshot. JSON to stdout."""

from __future__ import annotations

import argparse
import asyncio
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
import json
import os
from pathlib import Path
import sys
from typing import Any

import asyncpg

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from scripts.diagnostics.reconcile_supersedes_edges import (
    DEFAULT_DB_URL,
    _validated_graph_name,
    supersession_gaps,
)
from src import local_embedding_model
from src.embeddings import DEFAULT_MODEL_KEY, EmbeddingsService, KNOWN_MODELS


type Pair = tuple[str, str]
type Section = dict[str, Any]


def tag_drift(expected: set[Pair], projected: set[Pair], limit: int) -> Section:
    missing, extra = expected - projected, projected - expected
    absent = {did for did, _ in missing}
    surplus = {did for did, _ in extra}
    return {
        "discoveries": len(absent | surplus),
        "missing_pairs": len(missing),
        "extra_pairs": len(extra),
        "without_projection": len(absent - {did for did, _ in projected}),
        "missing_only": len(absent - surplus),
        "extra_only": len(surplus - absent),
        "both": len(absent & surplus),
        "sample_ids": sorted(absent | surplus)[:limit],
    }


def relation_pair(src: str, dst: str) -> Pair:
    """Use the same ordering on both sides, independent of database collation."""
    return (src, dst) if src <= dst else (dst, src)


def overlap(sql: set, legacy: set) -> dict[str, int]:
    return {
        "shared": len(sql & legacy),
        "sql_only": len(sql - legacy),
        "legacy_only": len(legacy - sql),
    }


async def compare_legacy(
    conn: asyncpg.Connection,
    graph: str,
    ids: set[str],
    edges: Mapping[str, set[Pair]],
    concepts: dict[str, asyncpg.Record],
    members: set[Pair],
    relations: set[tuple[str, str, float]],
) -> Section:
    """Read leftover label tables as SQL. No graph backend, LOAD or Cypher."""
    graph = _validated_graph_name(graph)
    labels = await conn.fetch(
        "SELECT relname FROM pg_class WHERE relnamespace = to_regnamespace(quote_ident($1))",
        graph,
    )
    needed = {
        "Discovery",
        "Concept",
        "ABOUT",
        "RELATES_TO",
        "RELATED_TO",
        "RESPONDS_TO",
        "SUPERSEDES",
    }
    missing = needed - {row["relname"] for row in labels}
    if missing:
        return {"state": "unavailable", "missing_labels": sorted(missing)}

    result: Section = {"state": "compared"}

    async def vertices(label: str, section: str, sql_keys: set[str]) -> dict[str, str]:
        rows = await conn.fetch(f"""
            SELECT id::text, properties::text::jsonb ->> 'id' FROM "{graph}"."{label}"
        """)
        valid = {gid: key for gid, key in rows if key}
        keys = set(valid.values())
        result[section] = {
            **overlap(sql_keys, keys),
            "missing_key": len(rows) - len(valid),
            "duplicate_keys": len(valid) - len(keys),
        }
        return valid

    old_ids = await vertices("Discovery", "discoveries", ids)
    old_concepts = await vertices("Concept", "concepts", set(concepts))
    legacy_definitions = await conn.fetch(f"""
        SELECT properties::text::jsonb ->> 'id', properties::text::jsonb ->> 'label',
               properties::text::jsonb -> 'source_tags'
        FROM "{graph}"."Concept"
    """)
    result["changed_labels"] = sum(
        label != concepts[key]["label"]
        for key, label, _ in legacy_definitions
        if key in concepts
    )
    changed = malformed = 0
    for key, _, raw in legacy_definitions:
        tags = json.loads(raw) if raw else None
        if not isinstance(tags, list) or not all(isinstance(t, str) for t in tags):
            malformed += 1
        elif key in concepts and set(tags) != set(concepts[key]["source_tags"]):
            changed += 1
    result["changed_tag_sets"] = changed
    result["invalid_source_tags"] = malformed
    for label, current in (
        ("RELATED_TO", edges["related"]),
        ("RESPONDS_TO", edges["responds_to"]),
        ("SUPERSEDES", edges["supersedes"]),
        ("ABOUT", members),
        ("RELATES_TO", relations),
    ):
        # ConceptExtractor emits one edge per unordered pair. Older runs can
        # have persisted both orientations, even with different strengths.
        relation = label == "RELATES_TO"
        sources = old_concepts if relation else old_ids
        targets = old_concepts if relation or label == "ABOUT" else old_ids
        strength = (
            "(properties::text::jsonb ->> 'strength')::real" if relation else "NULL"
        )
        rows = await conn.fetch(f"""
            SELECT start_id::text, end_id::text, {strength} FROM "{graph}"."{label}"
        """)
        pairs, weighted = set(), set()
        unresolved = 0
        for start, end, weight in rows:
            src, dst = sources.get(start), targets.get(end)
            if not src or not dst:
                unresolved += 1
                continue
            if relation:
                src, dst = relation_pair(src, dst)
                weighted.add((src, dst, weight))
            pairs.add((src, dst))
        sql = {(s, t) for s, t, _ in current} if relation else current
        result[label] = {
            **overlap(sql, pairs),
            "legacy_rows": len(rows),
            "unresolved_endpoints": unresolved,
        }
        if relation:
            result["relations_with_strength"] = overlap(current, weighted)
        if label == "ABOUT":
            result["discoveries_with_membership"] = overlap(
                {s for s, _ in members}, {s for s, _ in pairs}
            )
    return result


async def graph_report(
    conn: asyncpg.Connection,
    *,
    compare_age: str | None = None,
    sample_ids: int = 0,
) -> Section:
    rows = await conn.fetch("""
        SELECT id, status, tags, related_to, response_to_id, response_type, created_at
        FROM knowledge.discoveries
    """)
    ids = {row["id"] for row in rows}
    tags = {(row["id"], tag) for row in rows for tag in row["tags"] or []}
    projected = {
        (did, tag)
        for did, tag in await conn.fetch(
            "SELECT discovery_id, tag FROM knowledge.discovery_tags"
        )
    }
    edges: dict[str, set[Pair]] = defaultdict(set)
    # A reopened discovery retains the old edge for provenance and physical
    # comparison. Mirror kg_get_superseded_by for current replacement coverage.
    retired = set()
    response_types = {}
    for src, dst, kind, response_type, inactive in await conn.fetch("""
        SELECT src_id, dst_id, edge_type, response_type,
               edge_type = 'supersedes' AND
                 coalesce((metadata->>'inactive_on_reopen')::boolean, false)
        FROM knowledge.discovery_edges
    """):
        edges[kind].add((src, dst))
        if inactive:
            retired.add((src, dst))
        if kind == "responds_to":
            response_types[src, dst] = response_type
    related = {
        (r["id"], dst)
        for r in rows
        for dst in r["related_to"] or []
        if dst and dst != r["id"]
    }
    replies = {
        (r["id"], r["response_to_id"]) for r in rows if r["response_to_id"] is not None
    }
    replacements = edges["supersedes"] - retired
    targets, unresolved = await supersession_gaps(conn, replacements)
    superseded = {r["id"] for r in rows if r["status"] == "superseded"}
    no_edge = superseded - {dst for _, dst in replacements}

    concepts = {
        r["concept_id"]: r
        for r in await conn.fetch("""
        SELECT concept_id, label, source_tags, updated_at FROM knowledge.concepts
    """)
    }
    members = {
        (did, cid)
        for did, cid in await conn.fetch(
            "SELECT discovery_id, concept_id FROM knowledge.discovery_concepts"
        )
    }
    relation_rows = await conn.fetch("""
        SELECT src_concept_id, dst_concept_id, strength FROM knowledge.concept_relations
    """)
    relations = {(*relation_pair(a, b), weight) for a, b, weight in relation_rows}
    # ConceptExtractor takes the union of discoveries for each concept's tags.
    by_tag: dict[str, set[str]] = defaultdict(set)
    for did, tag in tags:
        by_tag[tag].add(did)
    expected = {
        (did, cid)
        for cid, concept in concepts.items()
        for tag in concept["source_tags"]
        for did in by_tag[tag]
    }
    missing_members = expected - members
    created = {r["id"]: r["created_at"] for r in rows}
    report = {
        "discoveries": len(ids),
        "links": {
            "missing_related_edges": len(related - edges["related"]),
            "missing_response_edges": len(replies - edges["responds_to"]),
            "edge_only_related": len(edges["related"] - related),
            "edge_only_responses": len(edges["responds_to"] - replies),
            "response_type_mismatches": sum(
                response_types[pair] != row["response_type"]
                for row in rows
                if (pair := (row["id"], row["response_to_id"])) in response_types
            ),
            "dangling_row_links": sum(dst not in ids for _, dst in related | replies),
            "dangling_edges": sum(
                s not in ids or t not in ids
                for pairs in edges.values()
                for s, t in pairs
            ),
        },
        "supersession": {
            "active_edges": len(replacements),
            "retired_on_reopen": len(retired),
            "superseded": len(superseded),
            "without_edge": len(no_edge),
            "reply_only": len(no_edge) - len(unresolved),
            "without_edge_or_reply": len(unresolved),
            "other_target_statuses": dict(Counter(str(t["status"]) for t in targets)),
            "sample_unresolved_ids": unresolved[:sample_ids],
        },
        "tag_drift": tag_drift(tags, projected, sample_ids),
        "concepts": {
            "count": len(concepts),
            "without_members": len(concepts.keys() - {c for _, c in members}),
            "memberships": len(members),
            "covered_discoveries": len({d for d, _ in members}),
            "missing_memberships_from_current_tags": len(missing_members),
            "missing_on_newer_discoveries": sum(
                created[did] > concepts[cid]["updated_at"]
                for did, cid in missing_members
            ),
            "extra_memberships_from_current_tags": len(members - expected),
            "relation_rows": len(relation_rows),
            "relation_pairs": len({(a, b) for a, b, _ in relations}),
            "relations_with_strength": len(relations),
            "dangling_relations": sum(
                a not in concepts or b not in concepts for a, b, _ in relations
            ),
        },
    }
    if compare_age is not None:
        report["legacy"] = await compare_legacy(
            conn, compare_age, ids, edges, concepts, members, relations
        )
    return report


async def embedding_snapshot(
    conn: asyncpg.Connection,
    model: str,
    check_content: int,
) -> tuple[Section, list[asyncpg.Record]]:
    service = EmbeddingsService("minilm" if model == "numpy" else model)
    table = service.table_name  # Registry-controlled, never an input identifier.
    name = (
        local_embedding_model.VECTOR_LABEL if model == "numpy" else service.model_name
    )
    result = {"model": model, "table": table, "expected_label": name}
    if not await conn.fetchval("SELECT to_regclass($1::text) IS NOT NULL", table):
        return {**result, "state": "table_absent"}, []

    stats = await conn.fetchrow(
        f"""
        SELECT count(*) FILTER (WHERE d.id IS NULL) AS orphan_rows,
               count(*) FILTER (WHERE d.id IS NOT NULL AND e.embedding IS NULL) AS missing,
               count(*) FILTER (WHERE d.id IS NOT NULL AND e.embedding IS NOT NULL
                                AND e.model_name IS DISTINCT FROM $1) AS different_label,
               count(*) FILTER (WHERE d.id IS NOT NULL AND e.embedding IS NOT NULL
                                AND e.model_name = $1) AS matching_label,
               count(*) FILTER (WHERE e.embedding IS NOT NULL AND e.model_name = $1
                                AND e.updated_at < coalesce(d.updated_at, d.created_at)) AS older_timestamp
        FROM knowledge.discoveries d FULL JOIN {table} e ON e.discovery_id = d.id
    """,
        name,
    )
    sample = []
    if check_content:
        from src.mcp_handlers.knowledge.limits import EMBED_DETAILS_WINDOW

        sample = await conn.fetch(
            f"""
            SELECT d.id, d.summary, left(d.details, $2) AS details, e.embedding,
                   e.updated_at < coalesce(d.updated_at, d.created_at) AS older
            FROM knowledge.discoveries d JOIN {table} e ON e.discovery_id = d.id
            WHERE e.model_name = $1 AND e.embedding IS NOT NULL
            ORDER BY older DESC NULLS LAST, coalesce(d.updated_at, d.created_at) DESC, d.id
            LIMIT $3
        """,
            name,
            EMBED_DETAILS_WINDOW,
            check_content,
        )
    return {**result, "state": "measured", **stats}, sample


def cached_encoder(model: str, name: str) -> Any:
    if model == "numpy":
        directory = local_embedding_model.model_directory()
        for filename, digest in local_embedding_model.FILES.items():
            if local_embedding_model._digest(directory / filename) != digest:
                raise ValueError("invalid cached MiniLM weights")
        return local_embedding_model.MiniLM(directory)

    from sentence_transformers import SentenceTransformer

    return SentenceTransformer(
        name, local_files_only=True, trust_remote_code=False, device="cpu"
    )


def content_distances(
    sample: Sequence[asyncpg.Record],
    encoder: Any,
    sample_ids: int,
) -> Section:
    """Measure vector agreement. A timestamp gap by itself says nothing about content."""
    import numpy as np
    from src.storage.knowledge_graph_local_search import _decode_vector, _text

    distances = []
    invalid = 0
    for row in sample:
        text = _text(row["summary"], row["details"])
        new = encoder.encode(text, normalize_embeddings=True, show_progress_bar=False)
        stored = _decode_vector(row["embedding"])
        if stored is None or stored.shape != new.shape:
            invalid += 1
            continue
        a, b = stored.astype(float), new.astype(float)
        norm = np.linalg.norm(a) * np.linalg.norm(b)
        if not np.isfinite(norm) or not norm:
            invalid += 1
            continue
        distance = float(1 - np.clip(a @ b / norm, -1, 1))
        distances.append((distance, row["id"]))
    distances.sort(reverse=True)
    return {
        "state": "measured" if distances else "no_valid_vectors",
        "sampled": len(sample),
        "older_timestamp": sum(bool(r["older"]) for r in sample),
        "invalid_vectors": invalid,
        "compared": len(distances),
        "max_cosine_distance": distances[0][0] if distances else None,
        "median_cosine_distance": float(np.median([d for d, _ in distances]))
        if distances
        else None,
        "largest_distances": [
            {"id": did, "distance": d} for d, did in distances[:sample_ids]
        ],
    }


async def collect(args: argparse.Namespace) -> Section:
    conn = await asyncpg.connect(os.getenv("DB_POSTGRES_URL") or DEFAULT_DB_URL)
    try:
        async with conn.transaction(isolation="repeatable_read", readonly=True):
            timestamp = await conn.fetchval("SELECT transaction_timestamp()")
            report = await graph_report(
                conn, compare_age=args.compare_age, sample_ids=args.sample_ids
            )
            report["as_of"] = timestamp.isoformat()
            embeddings, sample = await embedding_snapshot(
                conn, args.model, args.check_content
            )
            report["embeddings"] = embeddings
    finally:
        await conn.close()

    # Release the snapshot before loading weights or computing any vectors.
    if args.check_content:
        if not sample:
            embeddings["content"] = {"state": "no_matching_vectors"}
        else:
            try:
                encoder = cached_encoder(args.model, embeddings["expected_label"])
                embeddings["content"] = content_distances(
                    sample, encoder, args.sample_ids
                )
            except (ImportError, OSError, ValueError, RuntimeError) as exc:
                embeddings["content"] = {
                    "state": "unavailable",
                    "error": type(exc).__name__,
                }
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--compare-age",
        nargs="?",
        const="",
        metavar="SCHEMA",
        help="Compare remaining legacy label tables (defaults to DB_AGE_GRAPH or governance_graph)",
    )
    parser.add_argument(
        "--sample-ids",
        type=int,
        default=0,
        metavar="N",
        help="Include up to N discovery IDs per sample (default counts only)",
    )
    parser.add_argument(
        "--model",
        choices=[*KNOWN_MODELS, "numpy"],
        default="numpy"
        if local_embedding_model.local_runtime_active()
        else DEFAULT_MODEL_KEY,
        help="Which model label and embedding table to inspect",
    )
    parser.add_argument(
        "--check-content",
        type=int,
        default=0,
        metavar="N",
        help="Re-encode up to N matching rows locally, older vectors first",
    )
    args = parser.parse_args(argv)
    if args.check_content < 0 or args.sample_ids < 0:
        parser.error("sample sizes must be nonnegative")
    try:
        report = asyncio.run(collect(args))
    except (asyncpg.PostgresError, OSError, ValueError) as exc:
        print(f"KG snapshot unavailable ({type(exc).__name__})", file=sys.stderr)
        return 2
    print(json.dumps(report, sort_keys=True, indent=2, allow_nan=False))
    if args.compare_age is not None and report["legacy"]["state"] != "compared":
        return 2
    if args.check_content and report["embeddings"]["content"]["state"] != "measured":
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
