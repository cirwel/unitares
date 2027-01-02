"""Transitive lineage-succession reachability over canonical relational
``core.identities``, wired in SHADOW mode by default over the archival decision.

Single-hop ``_live_lineage_parent_ids`` marks a parent "superseded" when it has
an active, recent child whose ``spawn_reason`` is a SUCCESSION. Registered
dispatched-child and context-continuation reasons keep the parent live by
design (#779, #1485). The flat one-hop pass misses a chain ``P -> M -> C`` where
the intermediate ``M`` has exited but a deeper descendant ``C`` is live: ``P``'s
lineage continued, but one hop can't see past the stale ``M``.

This module computes the TRANSITIVE succession-ancestor set from a single
authoritative source:

  * A recursive CTE over ``core.identities`` (``fetch_succession_ancestors``),
    applying the same succession filter as the single-hop pass (``spawn_reason``
    not in the canonical non-succession registry). Relational truth,
    deterministic, with no Apache AGE dependency.

Recoverable by construction: every failure path yields an EMPTY set, so a caller
keeps its existing single-hop behavior. The module can only ever ADD succeeded
ancestors; it never removes a caller's protection, and the caller's
``get_live_bindings`` gate stays the hard stop against retiring a still-running
agent. It is wired in SHADOW mode first (measure + log, no mutation) because
amplifying the superseded set on a correctness-critical archival path warrants
live evidence before it drives real archivals.

ACTIVATION PREREQUISITE (do not flip shadow -> active until this holds):
The transitive set enlarges the candidate pool that the liveness gate must
protect. The recurring false-archival bug is, at root, a *liveness-signal* gap:
ephemeral session agents do not spawn through the orchestrator, hold no
``agent:`` lease, and have no reliable runtime liveness signal — so prior fixes
fell back to stale ``agent_state`` and archived live work. The lease plane tracks
liveness for residents but not (yet) for those ephemeral agents. Before this set
drives real archivals, the gate must source liveness from the LEASE PLANE (with
ephemeral-agent liveness actually tracked there), not from ``agent_state``.
Until then, the single-hop ``get_live_bindings`` gate carries archival and this
module only measures.
"""

from __future__ import annotations

from typing import Iterable

from src.db import get_db
from src.identity.lineage_semantics import NON_SUCCESSION_SPAWN_REASONS
from src.logging_utils import get_logger

logger = get_logger(__name__)

# Spawn reasons that keep the parent LIVE by design — a child declaring one is
# NOT a successor (its parent is its still-running dispatcher / same session).
# Mirrors the single-hop exclusion in stuck.py::_live_lineage_parent_ids (#779).
# Every other reason (explicit, new_session, fleet_dispatch, ...) — and a NULL
# reason — is treated as a succession edge, exactly as the single-hop pass does,
# so the transitive set is a superset of the single-hop set, not a
# differently-scoped one. Unknown values therefore fail closed.
_NON_SUCCESSION_SPAWN_REASONS = NON_SUCCESSION_SPAWN_REASONS

# Hard cap on transitive depth; succession chains are shallow in practice
# (the live probe found depth-5 added only 2 nodes beyond depth-1).
_MAX_DEPTH = 5


async def reachable_ancestors(
    live_child_ids: Iterable[str], depth_limit: int = _MAX_DEPTH
) -> set[str]:
    """Transitive succession-ancestor UUIDs of the given live child agents.

    Returns the set of agent UUIDs that are ancestors (1..depth_limit hops) of
    any live child via SUCCESSION lineage, per the sole authoritative relational
    CTE over ``core.identities``. Returns an EMPTY set on empty input or ANY
    error — the caller then keeps its single-hop behavior.
    """
    child_ids = {c for c in live_child_ids if c}
    if not child_ids:
        return set()

    try:
        db = get_db()
    except Exception as e:  # pragma: no cover - defensive
        logger.warning("lineage_reachability: get_db failed (%s); no expansion", type(e).__name__)
        return set()

    try:
        return await _cte_ancestors(db, child_ids, depth_limit)
    except Exception as e:
        logger.warning("lineage_reachability: CTE failed (%s); no expansion", type(e).__name__)
        return set()


async def _cte_ancestors(db, child_ids: set[str], depth_limit: int) -> set[str]:
    """Recursive CTE over core.identities — succession-filtered transitive ancestors.

    Succession filter mirrors the single-hop pass: an edge counts unless its
    registered relationship permits a live parent (NULL counts as
    succession-eligible).
    """
    from src.db.mixins.identity import fetch_succession_ancestors

    depth = max(1, min(int(depth_limit), _MAX_DEPTH))
    async with db.acquire() as conn:
        return await fetch_succession_ancestors(
            conn, list(child_ids), list(_NON_SUCCESSION_SPAWN_REASONS), depth
        )


async def measure_transitive_expansion(
    live_child_ids: Iterable[str],
    single_hop_parent_ids: Iterable[str],
    depth_limit: int = _MAX_DEPTH,
) -> dict:
    """SHADOW measurement: what transitive succession-reachability WOULD add to
    the single-hop superseded set. Read-only — logs a summary and returns it,
    never mutates the archival decision.
    """
    single_hop = {p for p in single_hop_parent_ids if p}
    ancestors = await reachable_ancestors(live_child_ids, depth_limit)
    new_beyond_single_hop = ancestors - single_hop
    summary = {
        "single_hop": len(single_hop),
        "transitive_total": len(ancestors),
        "new_beyond_single_hop": len(new_beyond_single_hop),
    }
    if new_beyond_single_hop:
        logger.info(
            "lineage_reachability SHADOW: transitive would add +%d ancestor(s) "
            "beyond single-hop %s",
            len(new_beyond_single_hop),
            summary,
        )
    return summary
