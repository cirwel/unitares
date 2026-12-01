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
- **model**: the model the row itself recorded at write time
  (``provenance.s22_context.model``, from the call's runtime provenance, which
  the governance plugin stamps per tool call), else the identity's declared
  ``model_type``. Left out when it only repeats the harness (the Claude Code
  and Antigravity adapters declare their harness as ``model_type``) or is a
  placeholder.
- **subagent**: a row written from inside a subagent carries the driver's
  identity but says so (``s22_context.execution_scope == "subagent"``); the
  line then reads ``subagent:<type>`` after the harness, and its model is
  the row's own or none, and the purpose is left out: both identity facts
  are the driver's.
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
# The longer of the two shapes: harness · model · purpose, and
# harness · subagent:<type> · model (a subagent row shows no purpose).
_TOKEN_MAX, _PURPOSE_MAX, _SUBAGENT_PREFIX = 48, 24, "subagent:"
WRITER_LINE_MAX = max(
    _TOKEN_MAX * 2 + _PURPOSE_MAX + 2 * len(SEPARATOR),
    _TOKEN_MAX * 3 + len(_SUBAGENT_PREFIX) + 2 * len(SEPARATOR),
)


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
    if (
        isinstance(purpose, str)
        and _PURPOSE_RE.match(purpose.strip())
        and purpose.strip() not in _PLACEHOLDER_VALUES
    ):
        facts["purpose"] = purpose.strip()
    host_session = metadata.get("host_session")
    if isinstance(host_session, Mapping):
        harness = _token(host_session.get("harness"))
        if harness:
            facts["harness"] = harness
    return facts


def _write_context(provenance: Any) -> Mapping[str, Any]:
    if not isinstance(provenance, Mapping):
        return {}
    context = provenance.get("s22_context")
    return context if isinstance(context, Mapping) else {}


def _harness_at_write(provenance: Any) -> Optional[str]:
    return _token(_write_context(provenance).get("harness_type"))


def compose_writer_line(provenance: Any, facts: Optional[Mapping[str, str]]) -> Optional[str]:
    """``harness · model · purpose`` from what is known, or None when nothing is."""
    facts = facts or {}
    context = _write_context(provenance)
    harness = _harness_at_write(provenance) or facts.get("harness")
    if harness:
        harness = harness.replace("_", "-")
    scope = None
    # A row that recorded a model never shows another one: when its own value
    # cannot be displayed (too long for the line), the model is left out
    # rather than replaced by the identity's.
    recorded = context.get("model")
    row_has_model = (
        isinstance(recorded, str)
        and bool(recorded.strip())
        and recorded.strip().lower() not in _PLACEHOLDER_VALUES
    )
    model = _token(recorded)
    if context.get("execution_scope") == "subagent":
        subagent_type = _token(context.get("subagent_type"))
        scope = f"{_SUBAGENT_PREFIX}{subagent_type}" if subagent_type else "subagent"
        # The identity is the driver's; its declared model is not this row's.
    elif not row_has_model:
        model = facts.get("model")
    if model and harness and _same(model, harness):
        model = None
    # The declared purpose, like the declared model, is the driver session's.
    purpose = None if scope else facts.get("purpose")
    parts = [part for part in (harness, scope, model, purpose) if part]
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
