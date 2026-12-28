#!/usr/bin/env python3
"""
Re-embed the KG corpus into the active embedding model's table.

Reads every row in knowledge.discoveries, embeds summary + details with the
model selected by UNITARES_EMBEDDING_MODEL, and upserts into that model's
parallel pgvector table (see src/embeddings.py KNOWN_MODELS).

By default only discoveries with no vector in the target table are embedded
(recovery after installing sentence-transformers; existing vectors are not
touched). Pass --rebuild to rewrite every row (model migration).

Usage:
    UNITARES_EMBEDDING_MODEL=bge-m3 python scripts/migration/reembed_corpus.py
    UNITARES_EMBEDDING_MODEL=bge-m3 python scripts/migration/reembed_corpus.py --rebuild
    UNITARES_EMBEDDING_MODEL=bge-m3 python scripts/migration/reembed_corpus.py --limit 50 --dry-run

Idempotent: re-running fills only what is still missing (--rebuild upserts all).

Phase 2 of docs/plans/2026-04-20-kg-retrieval-rebuild.md.
"""

import argparse
import asyncio
import os
import sys
import time

# Add project root to path
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from src.db import get_db
from src.embeddings import (
    KNOWN_MODELS,
    DEFAULT_MODEL_KEY,
    EmbeddingsService,
)
from src.mcp_handlers.knowledge.limits import EMBED_DETAILS_WINDOW


def build_text(summary: str, details: str | None) -> str:
    """Embedding input, identical to what the server builds on store/refresh."""
    return f"{summary}\n{details[:EMBED_DETAILS_WINDOW] if details else ''}"


def select_targets(discoveries, already, rebuild: bool, limit: int | None):
    """Pick what to embed. The missing filter runs BEFORE --limit, so a limited
    backfill always advances through the rows that still lack a vector."""
    if not rebuild:
        discoveries = [d for d in discoveries if d[0] not in already]
    if limit:
        discoveries = discoveries[:limit]
    return discoveries


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser()
    parser.add_argument("--model", default=DEFAULT_MODEL_KEY,
                        help=f"Embedding model key (known: {list(KNOWN_MODELS)})")
    parser.add_argument("--limit", type=int, default=None, help="Max discoveries to re-embed")
    # 8, not 32: with the 6000-char EMBED_DETAILS_WINDOW a bge-m3 batch of 32
    # peaked near 14.5 GB on MPS (about 4.1 GB at the old 500-char window).
    parser.add_argument("--batch-size", type=int, default=8)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--rebuild", action="store_true",
                        help="Re-embed and overwrite EVERY discovery, including ones that "
                             "already have a vector (model migration). Default: only "
                             "discoveries with no vector in the target table.")
    parser.add_argument("--only-missing", action="store_true",
                        help="Deprecated no-op: this is now the default.")
    return parser


async def ensure_table_exists(db, table_qualified: str) -> None:
    """Raise a helpful error if the target table is missing.

    We don't auto-create here — the schema file is the source of truth. This is
    a precondition check, not a migration step.
    """
    schema, _, table = table_qualified.partition(".")
    async with db.acquire() as conn:
        exists = await conn.fetchval(
            """
            SELECT EXISTS (
                SELECT 1 FROM information_schema.tables
                WHERE table_schema = $1 AND table_name = $2
            )
            """,
            schema, table,
        )
    if not exists:
        raise SystemExit(
            f"Target table {table_qualified} does not exist. "
            f"Apply the schema first: psql -d governance -f db/postgres/embeddings_bge_m3_schema.sql"
        )


async def embedding_column_is_vector(db, table_qualified: str) -> bool:
    """Return True when ``table_qualified.embedding`` is a pgvector column."""
    schema, _, table = table_qualified.partition(".")
    async with db.acquire() as conn:
        udt = await conn.fetchval(
            """
            SELECT udt_name
            FROM information_schema.columns
            WHERE table_schema = $1
              AND table_name = $2
              AND column_name = 'embedding'
            """,
            schema,
            table,
        )
    return udt == "vector"


async def fetch_all_ids(db) -> list[tuple]:
    async with db.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT
                id,
                summary,
                COALESCE(details, '') AS details,
                COALESCE(updated_at, created_at) AS revision
            FROM knowledge.discoveries
            ORDER BY created_at DESC
            """
        )
    return [(r["id"], r["summary"], r["details"], r["revision"]) for r in rows]


async def fetch_already_embedded(
    db,
    table_qualified: str,
    *,
    local_mode: bool,
    model_name: str,
) -> set[str]:
    """Return discovery IDs that already have an up-to-date vector in ``table_qualified``.

    In pure-NumPy local mode, rows must match both ``model_name`` (``VECTOR_LABEL``)
    and the discovery's current revision so legacy sentence-transformers rows or
    stale edits are never skipped during recovery.
    """
    async with db.acquire() as conn:
        if local_mode:
            rows = await conn.fetch(
                f"""
                SELECT e.discovery_id
                FROM {table_qualified} e
                JOIN knowledge.discoveries d ON d.id = e.discovery_id
                WHERE e.model_name = $1
                  AND e.updated_at IS NOT DISTINCT FROM COALESCE(d.updated_at, d.created_at)
                """,
                model_name,
            )
        else:
            rows = await conn.fetch(f"SELECT discovery_id FROM {table_qualified}")
    return {r["discovery_id"] for r in rows}


async def upsert_batch(
    db,
    table_qualified: str,
    model_name: str,
    batch: list[tuple],
    *,
    column_is_vector: bool = True,
    local_mode: bool = False,
) -> int:
    if not batch:
        return 0
    rows_ok = 0
    async with db.acquire() as conn:
        for item in batch:
            discovery_id = item[0]
            embedding = item[1]
            revision = item[2] if len(item) > 2 else None
            if column_is_vector:
                vec_param = "[" + ",".join(f"{x:.7g}" if local_mode else str(x) for x in embedding) + "]"
                cast = "$2::vector"
            else:
                vec_param = [float(x) for x in embedding]
                cast = "$2::real[]"

            if local_mode:
                # Match KnowledgeGraphLocalSearch._refresh_embedding: DELETE + INSERT
                # avoids pgvector's BEFORE UPDATE trg_discovery_embeddings_updated_at
                # trigger so the discovery's exact revision survives in updated_at.
                async with conn.transaction():
                    await conn.execute(
                        f"DELETE FROM {table_qualified} WHERE discovery_id = $1",
                        discovery_id,
                    )
                    await conn.execute(
                        f"""
                        INSERT INTO {table_qualified} (discovery_id, embedding, model_name, updated_at)
                        VALUES ($1, {cast}, $3, $4)
                        """,
                        discovery_id,
                        vec_param,
                        model_name,
                        revision,
                    )
            else:
                await conn.execute(
                    f"""
                    INSERT INTO {table_qualified} (discovery_id, embedding, model_name)
                    VALUES ($1, {cast}, $3)
                    ON CONFLICT (discovery_id) DO UPDATE SET
                        embedding = EXCLUDED.embedding,
                        model_name = EXCLUDED.model_name,
                        updated_at = now()
                    """,
                    discovery_id,
                    vec_param,
                    model_name,
                )
            rows_ok += 1
    return rows_ok


async def main():
    parser = build_parser()
    args = parser.parse_args()

    if args.model not in KNOWN_MODELS:
        raise SystemExit(f"Unknown model {args.model!r}. Known: {list(KNOWN_MODELS)}")
    if args.rebuild and args.only_missing:
        parser.error("--rebuild and --only-missing are mutually exclusive.")

    # Force the embeddings service to use the chosen model regardless of env.
    svc = EmbeddingsService(model_key=args.model)
    table = svc.table_name
    use_local = svc._uses_local_model()
    stored_model_name = svc.model_name
    if use_local:
        from src import local_embedding_model

        if not local_embedding_model.ready():
            try:
                await asyncio.to_thread(local_embedding_model.prepare)
            except Exception as exc:
                raise SystemExit(
                    f"Pure-NumPy local embedding model failed to initialize: {exc}"
                ) from exc
            if not local_embedding_model.ready():
                raise SystemExit(
                    f"Pure-NumPy local embedding model not ready after prepare(): "
                    f"{local_embedding_model.state()}"
                )
        stored_model_name = local_embedding_model.VECTOR_LABEL
    print(f"Re-embedding corpus into {table} using {stored_model_name} ({svc.dim}d)")
    if args.dry_run:
        print("DRY RUN — no database writes will be performed.")

    db = get_db()
    await ensure_table_exists(db, table)
    col_is_vec = await embedding_column_is_vector(db, table) if use_local else True

    all_discoveries = await fetch_all_ids(db)
    already: set[str] = set()
    if not args.rebuild:
        already = await fetch_already_embedded(
            db, table, local_mode=use_local, model_name=stored_model_name
        )
    discoveries = select_targets(all_discoveries, already, args.rebuild, args.limit)
    if args.rebuild:
        print(f"Found {len(all_discoveries)} discoveries; rebuild mode embeds "
              f"{len(discoveries)} (existing vectors are overwritten)")
    else:
        n_already = sum(1 for d in all_discoveries if d[0] in already)
        print(f"Found {len(all_discoveries)} discoveries; {n_already} already embedded; "
              f"embedding {len(discoveries)}")

    if not discoveries:
        print("Nothing to do.")
        return

    t0 = time.perf_counter()
    total = 0
    bs = args.batch_size
    for i in range(0, len(discoveries), bs):
        chunk = discoveries[i : i + bs]
        texts = [build_text(item[1], item[2]) for item in chunk]
        embeddings = await svc.embed_batch(texts, batch_size=bs)

        if args.dry_run:
            total += len(chunk)
            print(f"  [dry-run] would upsert {len(chunk)} (processed {total}/{len(discoveries)})")
            continue

        pairs = [
            (chunk[j][0], embeddings[j], chunk[j][3] if len(chunk[j]) > 3 else None)
            for j in range(len(chunk))
        ]
        n = await upsert_batch(
            db,
            table,
            stored_model_name,
            pairs,
            column_is_vector=col_is_vec,
            local_mode=use_local,
        )
        total += n
        elapsed = time.perf_counter() - t0
        print(f"  upserted {n} ({total}/{len(discoveries)} · {elapsed:.1f}s)")

    elapsed = time.perf_counter() - t0
    print(f"\nDone. {total} embeddings written in {elapsed:.1f}s.")


if __name__ == "__main__":
    asyncio.run(main())
