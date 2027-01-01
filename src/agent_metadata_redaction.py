"""Agent metadata with its credentials withheld, for files written to disk.

``AgentMetadata.to_dict()`` is every field, including the agent's ``api_key``
and its bound session key. A keyed session id (``agent-{uuid12}-{tag}``) is a
bearer credential. A file on the server's disk outlives the request that wrote
it, so a writer that persists metadata to a file uses ``redacted_metadata``.
That view is built from an allowlist: a field reaches the file only when it is
named below, so a field added to AgentMetadata later stays out until someone
decides it belongs here.

Left out on purpose:
  api_key            the agent's ownership secret, compared in
                     agent_identity_auth.verify_agent_ownership.
  api_key_hash       its durable digest (core.identities.api_key_hash), the
                     same comparison's fallback after a registry reload.
  active_session_key the bound session id. A keyed id is kept only as its
                     audit reference (``active_session_ref``).
  preferences        an arbitrary caller-supplied dict; only its "verbosity"
                     key, the one the server reads, is kept.

The allowlist and the cleaning rules are the ones PR #3526 gives the export
package's metadata layer (src/mcp_handlers/introspection/export.py).
"""

from __future__ import annotations

import re
from typing import Any

from src.report_excerpt import scrub_credentials

# Copied as stored. None of these authenticates a caller.
PLAIN_FIELDS = (
    # The public UUID and the display handles other read surfaces
    # (observe, agent list) already show.
    "agent_id", "agent_uuid", "public_agent_id", "structured_id",
    "label", "auto_label",
    # Lifecycle state and its timestamps.
    "status", "version", "created_at", "last_update", "paused_at",
    "archived_at", "session_bound_at", "loop_detected_at",
    "loop_cooldown_until", "recovery_attempt_at", "last_response_at",
    "response_completed", "health_status", "tags",
    # Check-in bookkeeping: counts, timestamps and decision names.
    "total_updates", "recent_update_timestamps", "recent_decisions",
    # Declared lineage. thread_id is a grouping key, not something identity
    # resolution accepts as proof.
    "parent_agent_id", "spawn_reason", "thread_id", "node_index",
)
# Free text an agent or operator wrote, which could quote a secret: copied
# through scrub_credentials, which is best effort, not a guarantee.
TEXT_FIELDS = ("notes", "purpose")
# Keys a lifecycle event is written with (AgentMetadata.add_lifecycle_event,
# the durable pause and resume writers, pause expiry). Only reason is free
# text; pause_token is the paused_at timestamp.
LIFECYCLE_EVENT_KEYS = ("event", "timestamp", "reason", "actuation_id", "pause_token")
PREFERENCE_KEYS = ("verbosity",)

# Every string in the view, free text or not, also loses two kinds of
# credential that scrub_credentials has no pattern for:
#   - a keyed session id anywhere in the text (the shape stable_session._KEYED
#     accepts, unanchored). Agents are told to keep their client_session_id
#     across compaction, so it can turn up in notes and purposes. It becomes
#     its audit reference, which still correlates with audit.events.
#   - the agent's own api_key and bound session key, matched exactly. Shorter
#     values are not searched for: replacing them could rewrite unrelated text
#     such as timestamps, and the server issues no credential that short.
_KEYED_SESSION_IN_TEXT = re.compile(r"agent-[0-9a-f]{8}-[0-9a-f]{3}-[a-z2-7]{20}")
_MIN_OWN_SECRET_LEN = 8
REDACTED = "[REDACTED]"


def session_reference(session_key: Any) -> str | None:
    """The audit reference of a keyed session id, else None.

    audit_reference turns a keyed id into "csid:" plus a sha256 prefix, the
    value audit.events holds. It returns other session keys unchanged, and
    those can be a transport session id or a client address fingerprint, so
    no reference is kept for them.
    """
    from src.mcp_handlers.identity.stable_session import audit_reference, classify

    if not isinstance(session_key, str) or classify(session_key) != "keyed":
        return None
    return audit_reference(session_key)


def _clean(value: Any, own_secrets: tuple[str, ...], *, free_text: bool = False) -> Any:
    """Copy of value with credentials removed from every string in it.

    Keyed ids are replaced before the exact values: a legacy session key
    (agent-{uuid12}) is a prefix of the same agent's keyed id, and replacing
    it first would leave the keyed id's tag behind. The deterministic
    replacements also run before scrub_credentials, so a partial scrub cannot
    break up a value they would have matched.
    """
    if isinstance(value, str):
        text = _KEYED_SESSION_IN_TEXT.sub(
            lambda m: session_reference(m.group(0)) or REDACTED, value,
        )
        for secret in own_secrets:
            text = text.replace(secret, REDACTED)
        return scrub_credentials(text) if free_text else text
    if isinstance(value, dict):
        return {k: _clean(v, own_secrets, free_text=free_text) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_clean(v, own_secrets, free_text=free_text) for v in value]
    return value


def redacted_metadata(meta: Any) -> dict:
    """The allowlisted, credential-free view of an agent's metadata.

    ``meta`` is an AgentMetadata (anything with ``to_dict()``) or the dict
    ``to_dict()`` returns. None gives an empty dict.
    """
    if meta is None:
        return {}
    raw = meta.to_dict() if hasattr(meta, "to_dict") else dict(meta)
    own = tuple(
        s for s in (raw.get("api_key"), raw.get("api_key_hash"), raw.get("active_session_key"))
        if isinstance(s, str) and len(s) >= _MIN_OWN_SECRET_LEN
    )
    out = {k: _clean(raw[k], own) for k in PLAIN_FIELDS if k in raw}
    for key in TEXT_FIELDS:
        if key in raw:
            out[key] = _clean(raw[key], own, free_text=True)
    if "lifecycle_events" in raw:
        out["lifecycle_events"] = [
            {
                k: _clean(event[k], own, free_text=(k == "reason"))
                for k in LIFECYCLE_EVENT_KEYS if k in event
            }
            for event in (raw["lifecycle_events"] or [])
            if isinstance(event, dict)
        ]
    if "dialectic_conditions" in raw:
        # Structured entries the dialectic resolver writes; the original
        # condition text inside them is free text.
        out["dialectic_conditions"] = _clean(raw["dialectic_conditions"] or [], own, free_text=True)
    if "preferences" in raw:
        prefs = raw["preferences"] if isinstance(raw["preferences"], dict) else {}
        out["preferences"] = {k: _clean(prefs[k], own) for k in PREFERENCE_KEYS if k in prefs}
    if "active_session_key" in raw:
        out["active_session_ref"] = session_reference(raw["active_session_key"])
    return out
