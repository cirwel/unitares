"""Progressive MCP advertisement with a complete callable catalog.

The default listing exposes the core workflow plus ``list_tools``,
``describe_tool`` and ``use_tool``.  The complete mounted catalog remains the
federation contract and stays callable through ``use_tool`` after discovery.
Operators that need every schema up front can set
``UNITARES_TOOL_ADVERTISEMENT=full``.  Legacy ``GOVERNANCE_TOOL_MODE`` values
remain ignored so old deployment configuration cannot silently select a
different surface.
"""

from typing import Set
import os
import re

from src.tool_meta import (  # noqa: F401 -- compatibility re-exports
    TOOL_CATEGORIES,
    TOOL_OPERATIONS,
    TOOL_TIERS,
    TOOL_META_BY_NAME,
)

# The compact starting surface.  Every omitted public capability stays reachable
# through use_tool, whose nested dispatch re-enters the target transport path
# and runs its normal identity, validation, authorization, timeout, response,
# routing, and telemetry behavior.
PROGRESSIVE_MODE_TOOLS: Set[str] = {
    "start_session",
    "identity",
    "sync_state",
    "check_working_state",
    "record_result",
    "search_shared_memory",
    "store_finding",
    "request_review",
    "consult",
    "self_recovery",
    "file_claim",
    "list_tools",
    "describe_tool",
    "use_tool",
}

_ADVERTISEMENT_ENV = "UNITARES_TOOL_ADVERTISEMENT"
_VALID_ADVERTISEMENT_MODES = frozenset({"progressive", "full"})


def configured_tool_mode() -> str:
    """Resolve the process advertisement mode; invalid values fail open."""
    value = os.getenv(_ADVERTISEMENT_ENV, "progressive").strip().lower()
    return value if value in _VALID_ADVERTISEMENT_MODES else "full"


TOOL_MODE = configured_tool_mode()

# Deprecated import aliases, not independently maintained profiles. Runtime
# discovery below reads the registry and includes installed plugin tools too.
MINIMAL_MODE_TOOLS = set(TOOL_META_BY_NAME)
STANDARD_MODE_TOOLS = set(TOOL_META_BY_NAME)
LITE_MODE_TOOLS = set(TOOL_META_BY_NAME)
OPERATOR_READONLY_MODE_TOOLS = set(TOOL_META_BY_NAME)
OPERATOR_RECOVERY_MODE_TOOLS = set(TOOL_META_BY_NAME)


_REVISION_CALL = re.compile(r"\bupdate_finding\(([^()]*)\)")
_REVISION_KWARG = re.compile(r"""(\w+)\s*=\s*('[^']*'|"[^"]*"|true|false|\d+)""")
# knowledge(action=...) hints: the router is not in PROGRESSIVE_MODE_TOOLS
# either. Its hints also carry placeholders (`discovery_id=...`,
# `offset=latest_offset`), which the revision pattern does not accept.
_KNOWLEDGE_CALL = re.compile(r"\bknowledge\(([^()]*)\)")
_KNOWLEDGE_KWARG = re.compile(
    r"""(\w+)\s*=\s*('[^']*'|"[^"]*"|\.\.\.|true|false|\d+|[A-Za-z_]\w*)"""
)


def _use_tool_args(pairs) -> str:
    rendered = []
    for key, value in pairs:
        if value[0] in "'\"":
            rendered.append('"%s": "%s"' % (key, value[1:-1]))
        elif value == "...":
            rendered.append('"%s": "..."' % key)
        else:
            rendered.append('"%s": %s' % (key, value))
    return ", ".join(rendered)


def progressive_aware_hint(text: str, mode: str = None) -> str:
    """Rewrite bare update_finding(...) and knowledge(...) hints to use_tool.

    Neither update_finding nor the knowledge router is in
    PROGRESSIVE_MODE_TOOLS (advertising update_finding alone costs ~3.4 KB of
    tools/list against a down-only byte ratchet), so a progressive caller
    reaches them through use_tool. The advertised mode is per request
    (/v1/tools?mode=...), but an envelope is built without it, and TOOL_MODE
    is only the process default. use_tool(tool_name=...) is valid on both
    surfaces, so the rewrite is unconditional; ``mode`` is accepted for
    compatibility and ignored. A call whose arguments do not parse is left as
    written.
    """
    if "update_finding(" not in text and "knowledge(" not in text:
        return text

    def _rewrite(tool_name, kwarg):
        def _apply(match):
            body = match.group(1)
            pairs = kwarg.findall(body)
            if not pairs or kwarg.sub("", body).strip(" ,"):
                return match.group(0)
            return "use_tool(tool_name='%s', arguments={%s})" % (
                tool_name, _use_tool_args(pairs)
            )
        return _apply

    text = _REVISION_CALL.sub(_rewrite("update_finding", _REVISION_KWARG), text)
    return _KNOWLEDGE_CALL.sub(_rewrite("knowledge", _KNOWLEDGE_KWARG), text)


def advertised_tool_names_full() -> Set[str]:
    """Every registered dispatch tool plus the primary workflow aliases."""
    import src.mcp_handlers  # noqa: F401 -- settles decorators
    from src.mcp_handlers.decorators import get_tool_registry
    from src.mcp_handlers.tool_stability import AGENT_WORKFLOW_ALIASES

    return set(get_tool_registry()) | set(AGENT_WORKFLOW_ALIASES)


def get_tools_for_mode(mode: str = "full") -> Set[str]:
    """Return the advertised names for ``mode``.

    Only ``progressive`` narrows discovery.  ``full`` and every legacy or
    unknown value keep the complete catalog, preserving the old compatibility
    promise and failing open on configuration mistakes.
    """
    try:
        full = advertised_tool_names_full()
    except ImportError:
        # Dependency-free diagnostics may import this module. A live server
        # has its dependencies and must use the registry, including plugins.
        full = set(TOOL_META_BY_NAME)
    if str(mode or "").strip().lower() == "progressive":
        return set(PROGRESSIVE_MODE_TOOLS) & full
    return set(full)


# Mirrors src.agent_loop_detection.policy_actuation_posture() without importing
# it: this module must stay registry- and database-free during server start.
# tests/test_tool_modes.py holds the two posture sets equal.
_ACTUATION_POSTURE_NOTES = {
    "observe": " Here it is off.",
    "enforce": " Here it is on.",
}


def _actuation_posture_note() -> str:
    """State this server's actuator posture, or nothing when it is invalid.

    An invalid UNITARES_POLICY_ACTUATION makes every check-in fail, so the
    instructions do not guess at it.
    """
    posture = os.getenv("UNITARES_POLICY_ACTUATION", "observe").strip().lower()
    return _ACTUATION_POSTURE_NOTES.get(posture, "")


# Names when to check in. Without it, agents reading only these instructions
# closed a handed-off edit with record_result or a note and no check-in
# (MCP-only lifecycle runs, 2026-12-30). The examples come from the check-in
# guidance agents already get: a handoff or a revised belief, not a step
# merely completing.
_CHECKIN_SENTENCE = (
    "Call sync_state at milestones (a handoff, a revised belief): it records a "
    "check-in, raw recommendation, and effective action, and keeps a "
    "bounded excerpt of its report text."
)
# No longer than the default sentence: the default string sits under
# the 1,400-byte budget (tests/test_tool_modes.py).
_CHECKIN_SENTENCE_NO_ASSESSOR = (
    "Call sync_state at milestones (a handoff, a revised belief): it records a "
    "check-in and a bounded report excerpt; no assessor runs here, so no "
    "verdict or risk."
)


def _checkin_sentence() -> str:
    """What a check-in returns on this server (UNITARES_CHECKIN_ASSESSOR).

    An invalid value stops the server at startup, so it is not described.
    """
    from src.checkin_assessor import CheckinAssessorConfigError, assessor_enabled

    try:
        return _CHECKIN_SENTENCE if assessor_enabled() else _CHECKIN_SENTENCE_NO_ASSESSOR
    except CheckinAssessorConfigError:
        return _CHECKIN_SENTENCE


WORKSPACE_SETUP = "Local stdio: uvx unitares --workspace /absolute/root."


def build_server_instructions(mode: str = None) -> str:
    """Registry-free orientation, safe during server initialization.

    Byte budget: at most 1,400 UTF-8 bytes in every mode. Clients truncate
    this string, and it lands in every connected agent's context once per
    server. Claude Code transcripts from September 2026 carried only about
    the first 2,088 bytes of it, so the earlier 3,438-byte text lost its
    discovery route and its abridged-descriptions note in every session;
    one agent connected through both a local server and the hosted
    connector receives it twice. Keep what an agent must act on inside the
    budget; operator configuration (UNITARES_TOOL_ADVERTISEMENT, the
    ignored GOVERNANCE_TOOL_MODE) is documented in docs/INTERFACE_CONTRACT.md
    because an agent cannot set it. tests/test_tool_modes.py pins the budget
    and the position of every required phrase.

    The pause sentence is followed by this server's actual actuator posture
    (UNITARES_POLICY_ACTUATION), so an agent knows whether a check-in can
    pause it here instead of only what the default is.
    """
    requested = str(mode or TOOL_MODE).strip().lower()
    resolved = requested if requested in _VALID_ADVERTISEMENT_MODES else TOOL_MODE
    advertisement_guidance = (
        "The initial progressive tools/list is small. Otherwise call "
        "list_tools(lite=true), then describe_tool(tool_name, action), then "
        "use_tool(tool_name, arguments); authorization still applies."
        if resolved == "progressive"
        else
        "This server advertises the complete tools/list schema catalog up "
        "front. list_tools(lite=true) and describe_tool(tool_name, action) "
        "still work; use_tool remains available but is not needed."
    )
    return f"""UNITARES: a self-hosted, single-operator federation kernel for agent identity, claims and evidence, review, outcomes, and reconstruction. It is one operator-controlled server and authority domain and does not replicate state across independent servers. {WORKSPACE_SETUP}

search_shared_memory works before start_session.

To write, bind once with start_session(force_new=true), then pass its client_session_id. Lineage is declared, never inferred from a shared thread. {_checkin_sentence()} Inferred pauses are observational by default and do not block writes; only an operator-enabled actuator applies one.{_actuation_posture_note()} If paused, self_recovery(action='check') lists your options. Identity, archive, coordination, and existing-pause checks still apply. record_result grades a check-in against an outcome. Otherwise it is self-report. check_working_state reads without writing. Advertising a tool does not establish dependency readiness.

{advertisement_guidance} Parameter text is abridged. See describe_tool for details."""


def is_claude_desktop_client() -> bool:
    """
    Detect if MCP client is Claude Desktop (vs Cursor or other clients).

    Claude Desktop is more sensitive to hangs, so we exclude problematic tools.

    Returns:
        True if client appears to be Claude Desktop
    """
    # psutil is an OPTIONAL dependency (pyproject.toml, [project.optional-
    # dependencies].full), so a core install does not have it. Import it OUTSIDE
    # the try whose except clause names psutil.NoSuchProcess: `import psutil`
    # inside that try makes the name a function local, so on ImportError the
    # except TUPLE ITSELF raises UnboundLocalError, which propagates out of
    # should_include_tool and get_public_tool_definitions and takes tools/list
    # down entirely instead of degrading to "not Claude Desktop".
    try:
        import psutil
    except ImportError:
        psutil = None

    # Check parent process name (most reliable)
    if psutil is not None:
        try:
            current_process = psutil.Process()
            parent = current_process.parent()
            if parent:
                parent_name = parent.name().lower()
                if "claude" in parent_name:
                    return True
                # Check up the process tree
                for _ in range(3):
                    try:
                        if parent:
                            parent = parent.parent()
                            if parent:
                                parent_name = parent.name().lower()
                                if "claude" in parent_name:
                                    return True
                    except (psutil.NoSuchProcess, AttributeError):
                        break
        except (AttributeError, psutil.NoSuchProcess):
            pass

    # Check environment variables. Reached on a core install too: the process
    # walk is best-effort, this is not.
    if os.getenv("CLAUDE_DESKTOP") or os.getenv("ANTHROPIC_CLAUDE"):
        return True

    return False


# Tools to exclude for Claude Desktop (causes hangs/freezes)
#
# CAUTION before adding a name: is_claude_desktop_client() matches the substring
# "claude" anywhere in the parent process tree, so it returns True under Claude
# CODE as well as Claude Desktop (verified 2026-09-08 from a Claude Code
# session). While this set is empty that mis-detection decides nothing; the
# first name added here is excluded from BOTH clients, not just Desktop.
#
# `{}` here was an empty DICT annotated as Set[str] until 2026-09-08. Falsy and
# `in`-compatible either way, so nothing behaved differently -- but the first
# name added would have had to be added as a dict key.
# Add names as hangs are discovered, e.g. {"web_search"}.
CLAUDE_DESKTOP_EXCLUDED_TOOLS: Set[str] = set()


def should_include_tool(
    tool_name: str, mode: str = "full", client_type: str = None
) -> bool:
    """
    Check if a tool should be included in the specified mode and client type

    Args:
        tool_name: Name of the tool
        mode: "minimal", "standard", "lite", "full", or category name
        client_type: Optional client type override ("claude_desktop" or None for auto-detect)

    Returns:
        True if tool should be included
    """
    # No name is force-included: the mode set is the advertised surface, full
    # stop. (list_tools / describe_tool were force-included in every mode until
    # the 2026-09 surface cut; they are now ordinary members of lite/full.)
    allowed_tools = get_tools_for_mode(mode)
    if tool_name not in allowed_tools:
        return False

    # Check Claude Desktop exclusions. The empty-set guard comes FIRST: this
    # runs once per included tool per listing (42 calls for full), and
    # is_claude_desktop_client() walks up to four psutil process hops with no
    # caching. While CLAUDE_DESKTOP_EXCLUDED_TOOLS is empty the whole walk
    # decides nothing, so skipping it is behavior-preserving. The mechanism
    # stays wired: add a name to the set and detection resumes.
    if CLAUDE_DESKTOP_EXCLUDED_TOOLS and (
        client_type == "claude_desktop"
        or (client_type is None and is_claude_desktop_client())
    ):
        if tool_name in CLAUDE_DESKTOP_EXCLUDED_TOOLS:
            return False

    return True
