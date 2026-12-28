"""Cross-agent knowledge flow: who built on whose findings.

Reads canonical PostgreSQL related-discovery links via
``db.kg_query_knowledge_flow``: one row per directed ``(builder, source)``
agent pair, where the builder authored a discovery whose related link points at
a discovery the source authored. Agent ids are resolved to ``core.agents.label``
for display; an agent without a label is shown by id. Read-only.
"""

from __future__ import annotations

from typing import Any

DEFAULT_LIMIT = 25
MAX_LIMIT = 100


class GraphProbeError(RuntimeError):
    """Raised when the backing database is unavailable for a knowledge-flow query."""


def _unavailable_exceptions() -> tuple[type[BaseException], ...]:
    """Exception classes indicating the backing Postgres connection is unavailable."""
    exc_types: list[type[BaseException]] = [ConnectionError, TimeoutError, OSError]
    try:
        import asyncpg

        for name in (
            "ConnectionDoesNotExistError",
            "CannotConnectNowError",
            "ConnectionFailureError",
            "TooManyConnectionsError",
            "PostgresConnectionError",
            "InterfaceError",
        ):
            candidate = getattr(asyncpg, name, None)
            if isinstance(candidate, type) and issubclass(candidate, BaseException):
                exc_types.append(candidate)
    except ImportError:
        pass
    return tuple(exc_types)


def clamp_limit(raw: Any) -> int:
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return DEFAULT_LIMIT
    return max(1, min(MAX_LIMIT, value))


async def query_knowledge_flow(db: Any, *, limit: int = DEFAULT_LIMIT) -> dict[str, Any]:
    """Return the top builder→source pairs by related-link count from canonical SQL."""
    clamped = clamp_limit(limit)
    unavailable = _unavailable_exceptions()
    try:
        rows = await db.kg_query_knowledge_flow(limit=clamped)
    except unavailable as exc:
        raise GraphProbeError(f"knowledge flow database unavailable: {exc}") from exc

    flows = []
    for row in rows:
        if not isinstance(row, dict) and not hasattr(row, "get"):
            try:
                row = dict(row)
            except (TypeError, ValueError):
                continue
        builder, source = row.get("builder"), row.get("source")
        if not builder or not source:
            continue
        flows.append(
            {
                "builder": str(builder),
                "source": str(source),
                "links": int(row.get("links") or 0),
            }
        )

    labels: dict[str, str] = {}
    ids = sorted({f["builder"] for f in flows} | {f["source"] for f in flows})
    if ids:
        try:
            async with db.acquire() as conn:
                label_rows = await conn.fetch(
                    "SELECT id, label FROM core.agents WHERE id = ANY($1::text[])",
                    ids,
                )
        except unavailable as exc:
            raise GraphProbeError(f"knowledge flow agent label lookup unavailable: {exc}") from exc
        labels = {r["id"]: r["label"] for r in label_rows if r.get("label")}

    for flow in flows:
        flow["builder_label"] = labels.get(flow["builder"])
        flow["source_label"] = labels.get(flow["source"])

    return {"success": True, "graph_available": True, "limit": clamped, "flows": flows}
