"""A short, readable line saying who wrote a knowledge-graph row.

A row's ``by`` is the writer's display label at write time. Most labels are
minted automatically from a harness, a workspace and a UUID prefix
(``claude-cirwel#621308ab``), so ``by`` alone tells a reader little more than
the identity does. The writer line adds what the records already hold about
that writer, in a fixed order:

    harness · model · purpose        e.g.  claude-code · claude-opus-5-5 · review

- **harness**: the row's own write-time context
  (``provenance.s22_context.harness_type``), else the identity's declared host
  session (``metadata.host_session.harness``).
- **model**: the identity's declared ``model_type``. Left out when it only
  repeats the harness (many adapters declare their harness there) or is a
  placeholder.
- **purpose**: the identity's declared session purpose, when it is a single
  short word (``review``, ``debugging``); free-text descriptions are left out.

Every part is self-declared by the writer or its adapter and is not verified.
The line is display only: it is never read for identity resolution, search
filtering or policy, and it is composed at read time, so older rows get one
too and no stored record changes.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from typing import Any, Optional

from src.logging_utils import get_logger

logger = get_logger(__name__)

# One identifier, as model and harness names are written. Anything else (free
# text, an over-long value) is left out rather than shown cut. With the purpose
# bound this keeps a whole line within WRITER_LINE_MAX, which the lean digest
# relies on.
_TOKEN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/+@-]{0,47}$")
_PURPOSE_RE = re.compile(r"^[a-z][a-z_-]{0,23}$")
_PLACEHOLDER_VALUES = frozenset({"unavailable", "unknown", "none", "null"})
SEPARATOR = " · "
WRITER_LINE_MAX = 48 + len(SEPARATOR) + 48 + len(SEPARATOR) + 24


def _token(value: Any) -> Optional[str]:
    if not isinstance(value, str):
        return None
    value = value.strip()
    if not _TOKEN_RE.match(value) or value.lower() in _PLACEHOLDER_VALUES:
        return None
    return value


def _same(a: str, b: str) -> bool:
    """Harness names are written with either separator (claude_code, claude-code)."""
    return a.lower().replace("_", "-") == b.lower().replace("_", "-")


def writer_facts_from_identity(metadata: Any) -> dict[str, str]:
    """The writer-line facts an identity's metadata declares."""
    if not isinstance(metadata, Mapping):
        return {}
    facts: dict[str, str] = {}
    model = _token(metadata.get("model_type"))
    if model:
        facts["model"] = model
    purpose = metadata.get("purpose")
    if isinstance(purpose, str) and _PURPOSE_RE.match(purpose.strip()):
        facts["purpose"] = purpose.strip()
    host_session = metadata.get("host_session")
    if isinstance(host_session, Mapping):
        harness = _token(host_session.get("harness"))
        if harness:
            facts["harness"] = harness
    return facts


def _harness_at_write(provenance: Any) -> Optional[str]:
    if not isinstance(provenance, Mapping):
        return None
    context = provenance.get("s22_context")
    if not isinstance(context, Mapping):
        return None
    return _token(context.get("harness_type"))


def compose_writer_line(provenance: Any, facts: Optional[Mapping[str, str]]) -> Optional[str]:
    """``harness · model · purpose`` from what is known, or None when nothing is."""
    facts = facts or {}
    harness = _harness_at_write(provenance) or facts.get("harness")
    if harness:
        harness = harness.replace("_", "-")
    model = facts.get("model")
    if model and harness and _same(model, harness):
        model = None
    parts = [part for part in (harness, model, facts.get("purpose")) if part]
    return SEPARATOR.join(parts) if parts else None


async def load_writer_facts(agent_ids: Iterable[Any]) -> dict[str, dict[str, str]]:
    """Writer-line facts for each writer, from one batched identity read.

    Best-effort: a writer with no identity row, or a failed read, simply gets
    no facts, and its rows fall back to the write-time harness alone.
    """
    ids = sorted({agent_id for agent_id in agent_ids if isinstance(agent_id, str) and agent_id})
    if not ids:
        return {}
    try:
        from src.db import get_db

        records = await get_db().get_identities_batch(ids)
        if not isinstance(records, Mapping):
            return {}
    except Exception as exc:  # noqa: BLE001 — display enrichment never breaks a read
        logger.debug("[KG_SEARCH] writer facts lookup failed (non-fatal): %s", exc)
        return {}
    facts: dict[str, dict[str, str]] = {}
    for agent_id, record in records.items():
        if record is None:
            continue
        found = writer_facts_from_identity(getattr(record, "metadata", None))
        if found:
            facts[agent_id] = found
    return facts
