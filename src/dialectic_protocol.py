"""
Dialectic Protocol for Circuit Breaker Recovery

Implements peer-review dialectic protocol for autonomous circuit breaker recovery.
Enables agents to collaboratively resolve critical states without human intervention.

## Overview

When an agent triggers the circuit breaker (risk_score, a configured legacy
coherence-compatibility floor, or void_active), the system initiates a dialectic
recovery process. The coherence branch is not a health diagnosis. A reviewer is selected to engage
in a structured dialogue (thesis -> antithesis -> synthesis) to reach a consensus on recovery conditions.

## Protocol Flow

```
1. Circuit Breaker Triggers
   └─> Agent A paused (high risk, compatibility floor, or void active)

2. Reviewer Selection
   └─> System selects healthy Agent B (authority_score calculation)
       - Health score (40%): risk < 0.35 preferred
       - Track record (30%): successful reviews / total reviews
       - Domain expertise (20%): tag overlap with paused agent
       - Freshness (10%): recent updates (< 24h)

3. Dialectic Process
   ├─> Phase 1: THESIS
   │   └─> Agent A: "What I did, what I think happened"
   │       - root_cause: Agent's understanding
   │       - proposed_conditions: Suggested recovery conditions
   │       - reasoning: Explanation
   │
   ├─> Phase 2: ANTITHESIS
   │   └─> Agent B: "What I observe, my concerns"
   │       - observed_metrics: Current state metrics
   │       - concerns: Reviewer's concerns
   │       - reasoning: Counter-perspective
   │
   └─> Phase 3: SYNTHESIS (negotiation, up to max_rounds)
       └─> Both agents: Propose merged resolution
           - proposed_conditions: Merged conditions
           - root_cause: Agreed understanding
           - agrees: True when both agree
           - Convergence: Both agents agree on same proposal

4. Resolution Finalization
   ├─> Check hard limits (safety violations)
   ├─> Merge proposals intelligently
   └─> Create Resolution object (no party signatures: party-HMAC minting
       was retired in #2449; signature_version 3 marks such a record)

5. Execution
   └─> Resume Agent A with agreed conditions OR escalate to quorum
```

## Timeouts

- **Antithesis wait**: 2 hours (reviewer has 2 hours to respond)
- **Synthesis wait**: 1 hour per round (each synthesis round)
- **Total session**: 6 hours maximum

## Safety Checks

The `check_hard_limits()` function prevents resolutions that would:
- Disable governance system
- Bypass safety checks
- Remove monitoring
- Set risk thresholds > 0.90
- Set coherence thresholds < 0.1
- Include vague or meaningless conditions

## Convergence

Synthesis with `agrees=True` resolves the session immediately.
Three phases: thesis → antithesis → synthesis. No fourth phase.

## Usage Example

```python
from src.dialectic_protocol import DialecticSession, DialecticMessage, DialecticPhase

# Create session
session = DialecticSession(
    paused_agent_id="agent_a",
    reviewer_agent_id="agent_b",
    paused_agent_state={"risk_score": 0.75, "coherence": 0.35}
)

# Agent A submits thesis
thesis = DialecticMessage(
    phase="thesis",
    agent_id="agent_a",
    timestamp=datetime.now().isoformat(),
    root_cause="Risk threshold exceeded due to high complexity",
    proposed_conditions=["Reduce complexity to 0.3", "Monitor for 24h"],
    reasoning="I believe the issue was..."
)
result = session.submit_thesis(thesis, api_key_a)

# Agent B submits antithesis
antithesis = DialecticMessage(
    phase="antithesis",
    agent_id="agent_b",
    timestamp=datetime.now().isoformat(),
    observed_metrics={"risk_score": 0.75, "coherence": 0.35},
    concerns=["High risk score", "Legacy control-feedback floor crossed"],
    reasoning="I observe that..."
)
result = session.submit_antithesis(antithesis, api_key_b)

# Both agents negotiate synthesis
synthesis = DialecticMessage(
    phase="synthesis",
    agent_id="agent_a",
    timestamp=datetime.now().isoformat(),
    proposed_conditions=["Reduce complexity to 0.3", "Monitor for 24h"],
    root_cause="Agreed: Risk threshold exceeded",
    reasoning="We agree that...",
    agrees=True
)
result = session.submit_synthesis(synthesis, api_key_a)

# If converged, finalize resolution
if result.get("converged"):
    resolution = session.finalize_resolution()
    is_safe, violation = session.check_hard_limits(resolution)
    if is_safe:
        # Execute resolution (resume agent with conditions)
        pass
```

## Classes

- **DialecticPhase**: Enum for session phases (THESIS, ANTITHESIS, SYNTHESIS, RESOLVED, etc.)
- **ResolutionAction**: Enum for resolution actions (RESUME, BLOCK, ESCALATE, COOLDOWN)
- **DialecticMessage**: Individual message in the dialectic conversation
- **Resolution**: Final signed resolution with merged conditions
- **DialecticSession**: Main session manager implementing the protocol

## Functions

- **calculate_authority_score()**: Calculate reviewer authority score for selection

## Author

funk (governance agent)
Created: 2025-11-25

## Related Files

- `src/mcp_handlers/dialectic.py`: MCP tool handlers that use this protocol
- `src/governance_monitor.py`: Circuit breaker logic that triggers dialectic
"""

from dataclasses import dataclass, asdict
from typing import Optional, List, Dict, Any
from datetime import datetime, timedelta, timezone
from enum import Enum
import json
import hashlib
import hmac
import numpy as np

from src.dialectic_reviewed_work import read_reviewed_work_authorship


class DialecticPhase(Enum):
    """
    Phases of the dialectic process.

    The dialectic follows a structured progression:

    - **THESIS**: Initial phase where paused agent submits their understanding
    - **ANTITHESIS**: Reviewer responds with observations and concerns
    - **SYNTHESIS**: Negotiation phase where both agents propose merged resolutions
    - **RESOLVED**: Both agents have agreed and resolution is finalized
    - **FAILED**: Session failed (timeout, max rounds exceeded, error, etc.)
    """
    THESIS = "thesis"
    ANTITHESIS = "antithesis"
    SYNTHESIS = "synthesis"
    RESOLVED = "resolved"
    FAILED = "failed"


class ResolutionAction(Enum):
    """
    Possible resolution actions for a dialectic session.

    - **RESUME**: Resume agent with agreed conditions (most common)
    - **BLOCK**: Block permanently due to safety violation
    - **ESCALATE**: Escalate to quorum (multiple reviewers) if consensus not reached
    - **COOLDOWN**: Pause and retry later (temporary delay)
    """
    RESUME = "resume"          # Resume agent with conditions
    BLOCK = "block"            # Block permanently (safety violation)
    ESCALATE = "escalate"      # Escalate to quorum
    COOLDOWN = "cooldown"      # Pause and retry later


#: Transcript entries that are records, not protocol moves. A consult is an
#: outside verdict filed beside the review (dialectic action='consult'): it
#: never advances a phase, is never a verdict, and never resets a clock. Every
#: protocol scan already selects thesis/antithesis/synthesis by name; the one
#: place that read "the last message" unfiltered is get_last_update_timestamp.
NON_PROTOCOL_PHASES = frozenset({"consult"})


class AutomatedTrigger(str):
    """A ``trigger_source`` that only code in this process can supply.

    ``core.dialectic_sessions.trigger_source`` used to be guessed from
    substrings of the free-text ``reason``: "auto-recovery" or "auto-triggered"
    meant ``circuit_breaker``, "loop" meant ``loop_detection``. Both live
    ``loop_detection`` rows were agents writing "loop" in a review request
    (56bead4ed32ab6a5, "self-governance loop"; 755fe9368bb1c920, a PR
    review). Taking the value from an argument instead would not help: the
    params middleware passes unknown keys through, so any caller could claim
    to be an automated trigger.

    JSON cannot produce an instance of this class, so a value that arrives
    through the MCP tool is never one, and ``params_step`` strips
    ``trigger_source`` from external payloads as defense in depth. An
    in-process trigger passes ``trigger_source=AutomatedTrigger("circuit_breaker")``;
    every other request is recorded ``manual``, meaning only that a caller
    asked through the tool. ``manual`` partitions nothing further: probe and
    organic traffic both carry it, and they are separated by agent label
    (``src/dialectic_outcomes.py``).

    Authorization checks use exact-type verification (``type(v) is AutomatedTrigger``)
    and restrict ownership bypass to ``AUTOMATED_RECOVERY_TRIGGER_SOURCES``.
    """


#: Author identity used on server-generated recovery theses and KG records so
#: automatic dialectic recovery never impersonates the paused agent.
SYSTEM_RECOVERY_ACTOR_ID = "system"

#: Narrow allowlist of in-process ``AutomatedTrigger`` values authorized to
#: initiate automatic recovery on a durably paused agent without a caller
#: session binding or agent secret.
AUTOMATED_RECOVERY_TRIGGER_SOURCES = frozenset({"circuit_breaker"})


@dataclass
class DialecticMessage:
    """
    A message in the dialectic conversation.

    Represents a single contribution from either the paused agent or reviewer
    during the dialectic process.

    Attributes:
        phase: Message phase ("thesis", "antithesis", or "synthesis")
        agent_id: ID of the agent submitting this message
        timestamp: ISO timestamp of message submission
        root_cause: Agent's understanding of what caused the issue (thesis/synthesis)
        observed_metrics: Current state metrics observed by reviewer (antithesis)
        proposed_conditions: List of conditions for resumption (thesis/synthesis)
        reasoning: Natural language explanation of the message
        agrees: Whether agent agrees with current proposal (synthesis only)
        concerns: List of concerns raised by reviewer (antithesis)

    Example:
        ```python
        message = DialecticMessage(
            phase="thesis",
            agent_id="agent_a",
            timestamp=datetime.now().isoformat(),
            root_cause="Risk threshold exceeded due to high complexity",
            proposed_conditions=["Reduce complexity to 0.3", "Monitor for 24h"],
            reasoning="I believe the issue was caused by..."
        )
        ```
    """
    phase: str  # thesis, antithesis, synthesis
    agent_id: str
    timestamp: str
    root_cause: Optional[str] = None
    observed_metrics: Optional[Dict[str, Any]] = None
    proposed_conditions: Optional[List[str]] = None
    reasoning: Optional[str] = None
    agrees: Optional[bool] = None
    concerns: Optional[List[str]] = None

    def to_dict(self) -> Dict:
        """
        Convert message to dictionary for serialization.

        Returns:
            Dictionary representation of the message
        """
        return asdict(self)

    def sign(self, api_key: str) -> str:
        """
        Generate cryptographic signature for this message.

        Uses HMAC-SHA256 over canonical message JSON. HMAC keeps the API key in
        the cryptographic key position rather than concatenating it into the
        message being hashed.

        Args:
            api_key: Agent's API key for signing

        Returns:
            Hexadecimal signature string
        """
        message_json = json.dumps(self.to_dict(), sort_keys=True)
        return hmac.new(
            api_key.encode("utf-8"),
            message_json.encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()


def canonical_conditions(conditions) -> List[str]:
    """Conditions as the read path serves them: stringified, stripped, empties dropped.

    Mirrors ``_normalize_string_list`` for well-formed lists so that anything
    signed over conditions survives a PostgreSQL round trip. Order is kept;
    callers that need order-independence sort the result.
    """
    return [str(c).strip() for c in (conditions or []) if str(c).strip()]


@dataclass
class Resolution:
    """
    Final resolution of a dialectic session.

    Represents the agreed-upon outcome after both agents have converged
    on a synthesis. Includes merged conditions and root cause. The two
    signature fields stay in the record for every row, but only rows
    finalized before party-HMAC minting was retired (#2449) can hold one.

    Attributes:
        action: Resolution action (typically "resume")
        conditions: List of merged conditions for resumption
        root_cause: Agreed understanding of the root cause
        reasoning: Combined reasoning from both agents
        signature_a: Agent A's party HMAC on historical rows; "" on every
            row finalized since minting was retired (#2449)
        signature_b: Agent B's party HMAC on historical rows; "" likewise
        timestamp: ISO timestamp of resolution creation
        signature_version: Attestation scheme version. v1 (legacy, broken):
            both signatures over the same last-synthesis-message; reviewer's
            "signature" was over a message they never wrote. v2 (historical):
            each signature is over the canonical resolution payload (action +
            conditions + root_cause + reasoning + timestamp), independently
            signed with each agent's api_key. v2 signatures verify via
            verify_signatures(); v1 cannot be verified because the source
            message was not preserved. v3 (current): party-HMAC minting
            retired (#2449); both signature fields are present and empty by
            design, and describe_attestation reports the row as ``unsigned``
            with ``unsigned_by_design`` set.
        receipt: Deployment-signed receipt (``drr.v1``) over the stored record,
            attached only at the terminal "resolved" write and only when the
            deployment has an attestation key; a peer verifies it with the
            pinned public key alone. Omitted from to_dict() when empty so a
            deployment without a key stores and hashes exactly what it did
            before. Issuer-level, not party-level, non-repudiation; see
            ``src/dialectic_receipt.py``.

    The v2 attestation closed council 2026-05-06 NEW-2 — until then the
    bilateral cryptographic claim was effectively single-signer-with-two-
    keys. v2 minting was itself retired (#2449; decided 2026-09-25 as D5 in
    ``docs/proposals/archive/federation-trust-decisions-2026-09-25.md``): a
    symmetric HMAC the server computes with a key the server stores attests
    only that the server wrote the row. New sessions land at v3, unsigned.
    Historical rows are never stripped or backfilled: the v1 rows remain on
    disk with signature_version=1 and verify_signatures() returning False
    (intentionally — they are not provably bilateral), and v2 rows keep
    whatever signatures they were minted with.
    """
    action: str  # ResolutionAction
    conditions: List[str]
    root_cause: str
    reasoning: str
    signature_a: str  # Agent A's signature
    signature_b: str  # Agent B's signature
    timestamp: str
    signature_version: int = 1  # 3 = party HMAC retired (new rows); 2 = historical canonical-payload HMAC; default 1 for backward-compat decode of legacy on-disk rows
    receipt: str = ""  # drr.v1 deployment-signed receipt, attached at the terminal write when an attestation key is configured; "" otherwise (src/dialectic_receipt.py)

    def to_dict(self) -> Dict:
        """
        Convert resolution to dictionary for serialization.

        ``receipt`` is included only when non-empty, so a deployment with no
        attestation key persists the exact shape it always did.

        Returns:
            Dictionary representation of the resolution
        """
        data = asdict(self)
        if not data.get("receipt"):
            data.pop("receipt", None)
        return data

    def hash(self) -> str:
        """
        Generate hash of resolution for verification.

        Creates a deterministic hash of the resolution content (excluding signatures)
        for integrity verification and deduplication.

        Returns:
            Hexadecimal hash string
        """
        data = self.to_dict()
        data.pop("receipt", None)  # the receipt is over the record; it is not part of it
        resolution_json = json.dumps(data, sort_keys=True)
        return hashlib.sha256(resolution_json.encode()).hexdigest()

    def canonical_payload(self) -> bytes:
        """The deterministic byte-string both agents independently signed in v2.

        Kept for reading history: ``verify_signatures`` recomputes a
        historical v2 signature over it. Nothing mints over it any more
        (#2449).

        Excludes the signature fields themselves (signature_a, signature_b,
        signature_version) so verification can compare against signatures
        computed at finalization time. Lists are sorted for determinism so
        the same set of conditions always hashes identically regardless of
        merge ordering.

        Conditions are canonicalized the way the PostgreSQL read path serves
        them back (``_normalize_string_list`` in
        ``mcp_handlers/dialectic/session.py``: each entry stripped of
        surrounding whitespace, empty entries dropped). Without this, a
        resolution finalized with a padded condition signed one payload and,
        once the session was reloaded, verified against another — so
        ``verify_signatures()`` failed on a genuine bilateral row. Strip-and-
        drop is the identity on clean conditions, so signatures over clean
        rows are byte-for-byte unchanged; rows signed before this change
        whose conditions carried padding never verified after a reload and
        still do not (same honest degradation as v1). The stored conditions
        themselves are NOT modified here — only the bytes that are signed.
        """
        payload = {
            "action": self.action,
            "conditions": sorted(canonical_conditions(self.conditions)),
            "root_cause": self.root_cause,
            "reasoning": self.reasoning,
            "timestamp": self.timestamp,
        }
        return json.dumps(payload, sort_keys=True).encode("utf-8")

    @staticmethod
    def compute_signature(payload: bytes, api_key: str) -> str:
        """HMAC-SHA256 over the canonical payload, keyed on the agent's api_key.

        Retained for reading history only. ``finalize_resolution`` no longer
        calls it (#2449); its one production caller is ``verify_signatures``,
        which recomputes a historical v2 signature to check it.

        Originally (PR #411) this was raw `sha256(payload || ":" || api_key)`,
        which CodeQL py/weak-sensitive-data-hashing flagged because the rule
        treats raw-sha256-with-key as a misuse of the bare hash for password
        hashing. HMAC is the correct construction for "this agent attests to
        this payload": resists length-extension attacks and is what static
        analyzers recognize as a keyed-MAC.

        Wire-format change vs the immediately-prior raw-sha256: the bytes
        differ. Any v2 resolutions written between #411 merging and this PR
        landing will no longer verify_signatures() — same as the legacy v1
        rows, which is the correct degradation since neither is provably
        bilateral under the new construction.

        Symmetric scheme — verifier needs the api_key to recompute. The
        secrecy property is "an attacker without the api_key cannot forge a
        signature for a payload that another agent will accept." It is NOT a
        public-key signature; do not treat this as non-repudiation. For
        non-repudiation we'd need DPoP / asymmetric keys (decided shelved
 2026-04-19; and project memory
        identity-audit-2026-04-19). Issuer-level non-repudiation of the
        stored record is a separate, opt-in construction: the deployment-
        signed receipt in ``src/dialectic_receipt.py`` (Resolution.receipt).
        """
        if not api_key:
            return ""
        return hmac.new(api_key.encode("utf-8"), payload, hashlib.sha256).hexdigest()

    def verify_signatures(self, api_key_a: str, api_key_b: str) -> bool:
        """Verify both agents signed the canonical payload with their keys.

        Meaningful only for historical v2 rows. A row finalized since party-
        HMAC minting was retired (signature_version 3) carries no signature
        and always returns False, as does every other non-v2 row.

        Returns False (not raises) when verification is not possible, in any
        of the following cases:

        - signature_version != 2 (legacy v1 attestation cannot be verified
          because the source message was not preserved at the resolution
          level).
        - Either signature on the resolution is empty (unsigned).
        - Either api_key is empty (cannot recompute the expected signature).

        This makes "unverifiable" returnable as False rather than as a
        vacuous-True when both sides happen to be empty. Callers can branch
        on signature_version + signature emptiness to distinguish "legacy",
        "single-signer (LLM-assisted)", and "verifiable bilateral".
        """
        if self.signature_version != 2:
            return False
        if not self.signature_a or not self.signature_b:
            return False
        if not api_key_a or not api_key_b:
            return False
        payload = self.canonical_payload()
        expected_a = self.compute_signature(payload, api_key_a)
        expected_b = self.compute_signature(payload, api_key_b)
        # hmac.compare_digest for constant-time comparison — even though our
        # threat model is in-process trusted callers, using the right
        # primitive here costs nothing and documents intent.
        return (
            hmac.compare_digest(self.signature_a, expected_a)
            and hmac.compare_digest(self.signature_b, expected_b)
        )


# Attestation states a reader can distinguish without knowing the emptiness
# convention. See ``describe_attestation``.
ATTESTATION_BILATERAL = "bilateral"
ATTESTATION_SINGLE_SIGNER = "single_signer"
ATTESTATION_UNSIGNED = "unsigned"
ATTESTATION_LEGACY_V1 = "legacy_v1"

# signature_version values. v2 is the historical canonical-payload party HMAC;
# only v2 rows can verify. v3 is what finalize_resolution stamps since party-
# HMAC minting was retired (#2449): both signature fields present and empty by
# design. A new value rather than an unsigned v2 so that a record read on its
# own (an export, a drr.v1 verifier's input) says why it is unsigned.
SIGNATURE_VERSION_PARTY_HMAC = 2
SIGNATURE_VERSION_PARTY_HMAC_RETIRED = 3


def coerce_signature_version(value: Any) -> int:
    """Stored rows predate the field (-> 1); JSON round-trips may stringify it.

    Canonical here rather than in the read path, because two copies drifted:
    an independent reimplementation in ``describe_attestation`` mapped a stored
    ``0`` to 1 while ``mcp_handlers/dialectic/session.py`` mapped it to 0, so
    the same row could be described as legacy and reconstructed as version 0.
    Adversarial review 2026-09-08 caught it before either behaviour shipped.
    """
    try:
        return int(value) if value is not None else 1
    except (TypeError, ValueError):
        return 1


def describe_attestation(resolution) -> Optional[Dict[str, Any]]:
    """State, in the response, what party attestation a resolution actually carries.

    The stored record already holds everything needed to work this out, and
    ``verify_signatures`` already refuses to return a vacuous True on empty
    signatures. What was missing is that a reader had to know the convention:
    ``signature_version`` is a SCHEME label, not a claim that anyone signed, so
    ``{"signature_version": 2, "signature_a": "", "signature_b": ""}`` reads as
    a v2 attestation until you notice both signatures are empty strings. This
    is a presentation fix, not a correctness one -- nothing here changes what
    verification concludes.

    Party-HMAC minting is retired (#2449, decided 2026-09-25 as D5 in
    ``docs/proposals/archive/federation-trust-decisions-2026-09-25.md``). The
    scheme is symmetric and the server holds every key it would verify with,
    so a party HMAC the server computes says only that the server wrote the
    row, which the attributed row already says. ``finalize_resolution`` now
    stamps ``signature_version`` 3 with both signatures empty, and such a row
    reads as ``unsigned`` with ``unsigned_by_design`` True: expected, not a
    fault. Party-level non-repudiation remains a goal; its lever is
    asymmetric keys held by the agents, which is separate, unscheduled work.

    History is classified exactly as before and is never stripped or
    backfilled. For context on what that history holds, measured 2026-09-08 on
    the live corpus: 104 of 122 stored resolutions were already ``unsigned``
    (no agent had been minted with an api_key since 2026-01-29), and the only
    2026 rows carrying a signature (four, 2026-06-17 to 2026-06-24 UTC, all
    LLM-assisted) were keyed on the uuid-derived fallback that #2155 removed,
    so they are not attestations either. That measurement is telemetry, not
    the reason for retiring the scheme. ``unsigned_by_design`` is False on
    every historical row, including those unsigned ones: they were finalized
    while the scheme was still meant to mint.

    A v3 row carrying a signature string cannot come from
    ``finalize_resolution``; it would read as ``legacy_v1`` (present,
    unverifiable), the conservative reading for any non-v2 signature.

    Derived, never stored. Computed on the read path only: adding a field to
    ``Resolution.to_dict()`` would change ``Resolution.hash()``, which is served
    as ``resolution_hash``, and would alter the bytes the drr.v1 receipt is
    minted over. Deliberately small -- a boolean, no prose ``note`` field -- because
    ``dialectic(action='list')`` pages 50 sessions and a per-row constant string
    would re-inflate exactly the payload #1929's projection work cut down.

    Accepts a ``Resolution`` or the parsed ``resolution_json`` dict, and returns
    None for a session with no resolution.
    """
    if resolution is None:
        return None
    if isinstance(resolution, dict):
        get = resolution.get
    else:
        get = lambda key, default=None: getattr(resolution, key, default)  # noqa: E731

    signature_a = get("signature_a", "") or ""
    signature_b = get("signature_b", "") or ""
    version = coerce_signature_version(get("signature_version", None))

    signer_count = bool(signature_a) + bool(signature_b)
    if version != SIGNATURE_VERSION_PARTY_HMAC:
        state = ATTESTATION_LEGACY_V1 if signer_count else ATTESTATION_UNSIGNED
    elif signer_count == 2:
        state = ATTESTATION_BILATERAL
    elif signer_count == 1:
        state = ATTESTATION_SINGLE_SIGNER
    else:
        state = ATTESTATION_UNSIGNED

    return {
        "state": state,
        "signature_version": version,
        "signer_count": signer_count,
        "unsigned_by_design": (
            version == SIGNATURE_VERSION_PARTY_HMAC_RETIRED and signer_count == 0
        ),
    }


class DialecticSession:
    """
    Manages a dialectic session between paused agent (A) and reviewer (B).

    Implements the full protocol: thesis -> antithesis -> synthesis -> resolution.

    The session coordinates a structured dialogue where:
    1. Paused agent (A) submits thesis explaining their understanding
    2. Reviewer (B) submits antithesis with observations and concerns
    3. Both agents negotiate synthesis proposals until convergence
    4. Final resolution is created with merged conditions (unsigned: party-
       HMAC minting was retired in #2449)

    The session enforces timeouts, checks hard limits,
    and uses semantic matching to detect convergence.

    Session Types:
    - **recovery**: For paused/stuck agents (default)
    - **dispute**: For discovery disputes/corrections
    - **exploration**: For collaborative exploration between active agents (no resolution required)

    Attributes:
        paused_agent_id: ID of the agent that triggered circuit breaker (or initiating agent for exploration)
        reviewer_agent_id: ID of the healthy reviewer agent (or exploring partner)
        paused_agent_state: State snapshot of paused agent at session creation (optional for exploration)
        discovery_id: Optional ID of discovery being disputed (for discovery disputes)
        dispute_type: Optional type of dispute ("dispute", "correction", "verification")
        session_type: Type of session ("recovery", "dispute", "exploration")
        topic: Optional topic/theme for exploration sessions
        max_synthesis_rounds: Maximum number of synthesis negotiation rounds (default: 5, higher for exploration)
        transcript: List of DialecticMessage objects in the conversation
        phase: Current phase of the dialectic (DialecticPhase enum)
        synthesis_round: Current synthesis round number (0 = not started)
        resolution: Final Resolution object if session resolved (optional for exploration)
        created_at: Timestamp of session creation
        session_id: Unique 16-character session identifier
    """

    # Timeout constants
    # Rationale: Balance between giving agents time to think and preventing indefinite hangs.
    # MAX_ANTITHESIS_WAIT: Reviewer needs time to analyze paused agent's state and formulate response.
    #   2 hours allows for complex analysis while preventing reviewer from going AWOL.
    MAX_ANTITHESIS_WAIT = timedelta(hours=2)

    # MAX_SYNTHESIS_WAIT: Each negotiation round needs time for both agents to propose and agree.
    #   1 hour per round allows for thoughtful negotiation without dragging on.
    MAX_SYNTHESIS_WAIT = timedelta(hours=1)

    # MAX_TOTAL_TIME: Total session timeout prevents sessions from hanging indefinitely.
    #   6 hours = 2h antithesis + up to 4 rounds of synthesis (1h each) = reasonable upper bound.
    MAX_TOTAL_TIME = timedelta(hours=6)

    def __init__(self,
                 paused_agent_id: str,
                 reviewer_agent_id: Optional[str] = None,
                 paused_agent_state: Optional[Dict[str, Any]] = None,
                 discovery_id: Optional[str] = None,
                 dispute_type: Optional[str] = None,
                 session_type: str = "review",
                 topic: Optional[str] = None,
                 max_synthesis_rounds: int = 5,  # Default 5 rounds: allows negotiation while preventing infinite loops
                 reason: Optional[str] = None,
                 trigger_source: Optional[str] = None):
        self.paused_agent_id = paused_agent_id
        self.reviewer_agent_id = reviewer_agent_id
        self.paused_agent_state = paused_agent_state or {}  # Optional for exploration sessions
        # The marker is requester-declared, not verified authorship.  It lives
        # in the existing pause-state JSON so both persistence backends retain
        # it without a schema migration.
        self.reviewed_work_authorship = read_reviewed_work_authorship(
            self.paused_agent_state,
            expected_declared_by_agent_id=paused_agent_id,
        )
        self.discovery_id = discovery_id  # Optional: Link to discovery being disputed/corrected
        self.dispute_type = dispute_type  # Optional: "dispute", "correction", "verification", None (recovery)
        self.session_type = session_type  # "review", "recovery", "dispute", or "exploration"
        self.topic = topic  # Optional topic/theme for exploration sessions
        self.reason = reason  # Why the session was created (human-readable)
        # "manual" for any request made through the tool; an in-process trigger
        # names itself ("circuit_breaker"). See AutomatedTrigger.
        self.trigger_source = trigger_source
        # Exploration sessions can have more rounds (default: 10 for exploration, 5 for recovery)
        self.max_synthesis_rounds = max_synthesis_rounds if session_type != "exploration" else max(max_synthesis_rounds, 10)

        self.transcript: List[DialecticMessage] = []
        # Durable protocol-message frontier. PostgreSQL increments this only
        # when a phase/reviewer/revision-guarded append wins.
        self.transcript_revision = 0
        # Durable terminal-claim frontier. BEAM increments this while holding
        # the session row; other writers bind the value they observed.
        self.resolution_saga_revision = 0
        self.phase = DialecticPhase.THESIS
        self.synthesis_round = 0
        self.resolution: Optional[Resolution] = None
        self.awaiting_facilitation = False  # True when reviewer is stuck and no auto-replacement found

        self.created_at = datetime.now(timezone.utc)
        self.session_id = self._generate_session_id()

        # Set instance-level timeouts based on session type
        if self.session_type == "design_review":
            # Design reviews are long-lived collaborative sessions
            self._max_antithesis_wait = timedelta(days=7)
            self._max_synthesis_wait = timedelta(days=3)
            self._max_total_time = timedelta(days=30)
        elif self.session_type == "exploration":
            # Exploration sessions get longer timeouts
            self._max_antithesis_wait = timedelta(hours=24)
            self._max_synthesis_wait = timedelta(hours=6)
            self._max_total_time = timedelta(hours=72)
        else:
            # Use class-level constants for recovery/dispute sessions
            self._max_antithesis_wait = self.MAX_ANTITHESIS_WAIT
            self._max_synthesis_wait = self.MAX_SYNTHESIS_WAIT
            self._max_total_time = self.MAX_TOTAL_TIME

    def _generate_session_id(self) -> str:
        """
        Generate unique session ID.

        Creates a deterministic 16-character hash from agent IDs and creation timestamp.
        Ensures uniqueness while being human-readable.

        Returns:
            16-character hexadecimal session ID
        """
        session_data = f"{self.paused_agent_id}:{self.reviewer_agent_id or 'open'}:{self.created_at.isoformat()}"
        return hashlib.sha256(session_data.encode()).hexdigest()[:16]

    def submit_thesis(
        self,
        message: DialecticMessage,
        api_key: str = "",
        *,
        automated_trigger: Any = None,
    ) -> Dict[str, Any]:
        """
        Agent A submits thesis: "What I did, what I think happened"

        Requires root_cause. Recovery sessions also require at least one
        proposed condition; review/dispute/exploration sessions may begin from
        a position alone and let the reviewer propose conditions if needed.

        When ``automated_trigger`` is an in-process ``AutomatedTrigger`` in
        ``AUTOMATED_RECOVERY_TRIGGER_SOURCES`` matching ``self.trigger_source``,
        the thesis must be authored by ``SYSTEM_RECOVERY_ACTOR_ID`` rather than
        impersonating ``self.paused_agent_id``.
        """
        if automated_trigger is not None:
            trigger_value = (
                str(automated_trigger).strip()
                if type(automated_trigger) is AutomatedTrigger
                else ""
            )
            if (
                not trigger_value
                or trigger_value not in AUTOMATED_RECOVERY_TRIGGER_SOURCES
                or self.trigger_source != trigger_value
            ):
                return {
                    "success": False,
                    "error": "Invalid automated trigger for system recovery thesis",
                }
            if message.agent_id != SYSTEM_RECOVERY_ACTOR_ID:
                return {
                    "success": False,
                    "error": (
                        "Automated recovery thesis must be authored by "
                        f"'{SYSTEM_RECOVERY_ACTOR_ID}', not the paused agent"
                    ),
                }
        elif message.agent_id != self.paused_agent_id:
            return {"success": False, "error": "Only paused agent can submit thesis"}

        if self.phase != DialecticPhase.THESIS:
            return {"success": False, "error": f"Cannot submit thesis in phase {self.phase.value}"}

        # Content validation: thesis must explain what happened and propose conditions
        if not message.root_cause or not message.root_cause.strip():
            return {"success": False, "error": "Thesis requires root_cause: explain what you think happened"}

        if (
            self.session_type == "recovery"
            and (
                not message.proposed_conditions
                or len(message.proposed_conditions) == 0
            )
        ):
            return {"success": False, "error": "Thesis requires at least one proposed_condition for recovery"}

        self.transcript.append(message)
        self.phase = DialecticPhase.ANTITHESIS

        return {
            "success": True,
            "phase": self.phase.value,
            "session_id": self.session_id,
        }

    def submit_antithesis(self, message: DialecticMessage, api_key: str = "") -> Dict[str, Any]:
        """
        Agent B submits antithesis: "What I observe, my concerns"

        Requires reasoning. If no reviewer assigned, submitter becomes reviewer.
        """
        if self.reviewed_work_authorship.recuses(
            message.agent_id, paused_agent_id=self.paused_agent_id
        ):
            return {
                "success": False,
                "error": (
                    "Declared author of the reviewed work cannot serve as its "
                    "independent reviewer"
                ),
                "error_code": "REVIEWER_AUTHOR_CONFLICT",
            }

        # Auto-assign reviewer if none set
        if self.reviewer_agent_id is None:
            if message.agent_id == self.paused_agent_id:
                return {"success": False, "error": "Requestor cannot review their own session (use reviewer_mode='self' for self-review)"}
            self.reviewer_agent_id = message.agent_id

        if message.agent_id != self.reviewer_agent_id:
            return {"success": False, "error": "Only reviewer can submit antithesis"}

        if self.phase != DialecticPhase.ANTITHESIS:
            return {"success": False, "error": f"Cannot submit antithesis in phase {self.phase.value}"}

        # Content validation: antithesis must provide a counter-perspective
        if not message.reasoning or not message.reasoning.strip():
            return {"success": False, "error": "Antithesis requires reasoning: provide your counter-perspective or observations"}

        self.transcript.append(message)
        self.phase = DialecticPhase.SYNTHESIS
        self.synthesis_round = 1

        return {
            "success": True,
            "phase": self.phase.value,
            "session_id": self.session_id,
            "max_rounds": self.max_synthesis_rounds
        }

    def submit_synthesis(self, message: DialecticMessage, api_key: str = "") -> Dict[str, Any]:
        """
        Either agent (or third-party mediator) submits synthesis proposal.

        Args:
            message: Synthesis message with proposed resolution
            api_key: Deprecated, unused. Auth handled at handler layer.

        Returns:
            Status dict with convergence info
        """
        if self.reviewed_work_authorship.recuses(
            self.reviewer_agent_id, paused_agent_id=self.paused_agent_id
        ):
            return {
                "success": False,
                "converged": False,
                "blocked": "reviewer_author_conflict",
                "error": (
                    "The assigned reviewer is a declared author of the reviewed "
                    "work. Reassign an independent reviewer before synthesis."
                ),
                "phase": self.phase.value,
            }

        is_participant = message.agent_id in [self.paused_agent_id, self.reviewer_agent_id]

        # Verify phase
        if self.phase != DialecticPhase.SYNTHESIS:
            return {"success": False, "error": f"Cannot submit synthesis in phase {self.phase.value}"}

        # Check if we've exceeded max rounds
        if self.synthesis_round > self.max_synthesis_rounds:
            self.phase = DialecticPhase.FAILED
            return {
                "success": False,
                "error": "Max synthesis rounds exceeded",
                "action": "failed_max_rounds",
                "rounds": self.synthesis_round - 1
            }

        # Read the reviewer's standing verdict BEFORE recording this message.
        # Scanning after the append is a live bug in reviewer_mode='self', where the
        # paused agent IS the reviewer: the scan would find this very message and
        # read the agent's own approval as "the reviewer's latest verdict",
        # superseding its own earlier rejection.
        objection_stands = self._reviewer_objection_stands()
        reviewer_verdict_pending = self._reviewer_verdict_pending()

        # An independent reviewer's antithesis and synthesis verdict are two
        # separate protocol calls. Until the verdict arrives, the paused agent
        # must not win the gap between those calls with ``agrees=True`` and
        # resolve its own session. Refuse without recording: this is an ordering
        # guard, not a synthesis contribution or a facilitation request.
        if (
            message.agrees
            and message.agent_id == self.paused_agent_id
            and reviewer_verdict_pending
        ):
            return {
                "success": False,
                "converged": False,
                "blocked": "reviewer_verdict_pending",
                "error": (
                    "The independent reviewer has submitted an antithesis but has "
                    "not yet submitted its synthesis verdict. Wait for that verdict "
                    "before agreeing to resume."
                ),
                "phase": self.phase.value,
                "awaiting_facilitation": False,
            }

        # Repeat self-clear attempts are refused WITHOUT being recorded.
        #
        # Every persisted message refreshes core.dialectic_sessions.updated_at, and
        # the auto-resolve sweeper selects on `updated_at < now() - 2h`. So an agent
        # retrying more often than the threshold held a blocked session `active`
        # forever: never resolved, never failed, never facilitated. Recording the
        # FIRST attempt for each reviewer rejection preserves the audit signal;
        # refusing repeats without a write lets the session reach a terminal state.
        if (
            message.agrees
            and message.agent_id == self.paused_agent_id
            and objection_stands
            and self._paused_agent_already_answered_current_objection()
        ):
            return {
                "success": False,
                "converged": False,
                "blocked": "reviewer_objection_stands",
                "error": (
                    "Already answered: the reviewer's current rejection still stands "
                    "and this repeat was not recorded. Wait for a new reviewer verdict "
                    "or facilitator assignment before responding again."
                ),
                "phase": self.phase.value,
                "awaiting_facilitation": True,
            }

        # Store message
        self.transcript.append(message)

        # An interested party may not clear a standing objection.
        #
        # The paused agent wants to resume; the reviewer is the only check on that.
        # `agrees=True` from the paused agent, over a reviewer synthesis that said
        # agrees=False, is self-clearing rather than convergence. Measured on live
        # data 2026-08-09: 13 of 15 resolved non-probe sessions since 2026-06-28
        # resolved this way, median 2.2 minutes after the rejection — the reviewer's
        # verdict had never once blocked a resumption.
        #
        # This records the paused agent's response and routes it to independent
        # ratification rather than resolving. The orchestrated reviewer now remains
        # alive for a bounded continuation window and may post a later synthesis;
        # manual/self-review paths retain the facilitation fallback when no reviewer
        # is available. The paused agent still cannot turn its own acceptance into
        # authority to resume.
        # NOTE: no reviewer_mode='self' exemption. An earlier revision exempted
        # paused==reviewer on the grounds that there is no independent check to
        # override. The record refutes the premise: 17 self-review verdicts across 10
        # sessions, ALL agrees=True, not one self-rejection ever, and none since
        # 2026-06-28. The exemption was inert on the entire history and its only live
        # effect was to let a self-reviewer overturn its own rejection — the
        # self-certification hole under a new name.
        if (
            message.agrees
            and message.agent_id == self.paused_agent_id
            and objection_stands
        ):
            self.synthesis_round += 1
            self.awaiting_facilitation = True
            return {
                "success": True,
                "converged": False,
                "blocked": "reviewer_objection_stands",
                "phase": self.phase.value,
                "round": self.synthesis_round,
                "max_rounds": self.max_synthesis_rounds,
                "awaiting_facilitation": True,
                "reason": (
                    "The reviewer's standing verdict on this session is a rejection. "
                    "The paused agent cannot resolve its own session over that "
                    "objection."
                ),
                "operator_note": (
                    "The paused agent has no self-service resolution path from this "
                    "state. The reviewer may revise its verdict with a later "
                    "synthesis; otherwise an operator can assign a facilitator or "
                    "replacement reviewer with dialectic(action='reassign'). The "
                    "session remains awaiting facilitation until one of those occurs, "
                    "or until the reviewer has had its last word with the rejection "
                    "standing, when the dialectic sweep closes it as rejection_stands "
                    "(never an approval)."
                ),
            }

        # Convergence: agrees=True resolves immediately.
        # Thesis → Antithesis → Synthesis is three phases, not four.
        if message.agrees:
            self.phase = DialecticPhase.RESOLVED
            return {
                "success": True,
                "converged": True,
                "phase": self.phase.value,
                "rounds": self.synthesis_round,
                **({"synthesizer": message.agent_id} if not is_participant else {}),
            }

        # No convergence yet, continue negotiation
        self.synthesis_round += 1

        return {
            "success": True,
            "converged": False,
            "phase": self.phase.value,
            "round": self.synthesis_round,
            "max_rounds": self.max_synthesis_rounds,
        }

    def _reviewer_objection_stands(self) -> bool:
        """True when the reviewer's most recent synthesis verdict was a rejection.

        Only the reviewer's LAST verdict counts — a later `agrees=True` from the
        reviewer supersedes an earlier rejection, so a reviewer that is talked
        round still resolves the session normally. Returns False when there is no
        reviewer, or the reviewer has not yet returned a verdict.

        Keyed on "the last synthesis NOT from the paused agent" rather than "from the
        current reviewer_agent_id". That distinction is load-bearing: reassignment
        repoints `reviewer_agent_id` (and clears awaiting_facilitation) in
        `_apply_reviewer_reassignment`, so an id-keyed scan orphans the previous
        reviewer's rejection and the paused agent self-clears on its very next call.
        Reassignment must not be able to erase a recorded objection.

        Call this BEFORE appending the message under evaluation; see submit_synthesis.

        In reviewer_mode='self' the paused agent holds BOTH roles, so its own recorded
        rejection is the only verdict in existence — excluding paused-agent messages
        there would make the guard permanently blind to exactly the self-certification
        case it exists to stop.
        """
        self_review = self.reviewer_agent_id == self.paused_agent_id
        for msg in reversed(self.transcript):
            if getattr(msg, "phase", None) != "synthesis" or msg.agrees is None:
                continue
            if not self_review and msg.agent_id == self.paused_agent_id:
                continue
            return msg.agrees is False
        return False

    def _reviewer_verdict_pending(self) -> bool:
        """True after an independent antithesis and before its first verdict.

        The orchestrated reviewer posts antithesis and synthesis as separate calls.
        This state is therefore an expected short-lived protocol boundary, not a
        standing rejection and not a request for facilitation. Self-review is
        excluded because one identity necessarily submits both roles; its first
        agreeing synthesis remains the explicit self-review completion path.
        """
        if (
            self.reviewer_agent_id is None
            or self.reviewer_agent_id == self.paused_agent_id
        ):
            return False

        has_independent_antithesis = any(
            getattr(msg, "phase", None) == "antithesis"
            and msg.agent_id != self.paused_agent_id
            for msg in self.transcript
        )
        if not has_independent_antithesis:
            return False

        has_independent_verdict = any(
            getattr(msg, "phase", None) == "synthesis"
            and msg.agent_id != self.paused_agent_id
            and msg.agrees is not None
            for msg in self.transcript
        )
        return not has_independent_verdict

    def _paused_agent_already_answered_current_objection(self) -> bool:
        """True after one paused-agent response to the latest rejection.

        Every reviewer rejection opens exactly one response slot.  The old scan
        looked for *any* agreeing paused-agent synthesis in the whole transcript,
        so a later reviewer rejection still left the agent permanently unable to
        answer.  ``dialectic(get)`` correctly said the move was theirs, while the
        write path refused it and required operator reassignment.

        Scan only messages after the latest standing rejection.  Immediate
        retries remain unrecorded (so they cannot starve the liveness sweeper),
        but a genuinely new reviewer verdict starts a genuinely new round.
        """
        self_review = self.reviewer_agent_id == self.paused_agent_id
        latest_rejection_index = None
        for index in range(len(self.transcript) - 1, -1, -1):
            msg = self.transcript[index]
            if getattr(msg, "phase", None) != "synthesis" or msg.agrees is not False:
                continue
            if not self_review and msg.agent_id == self.paused_agent_id:
                continue
            latest_rejection_index = index
            break

        if latest_rejection_index is None:
            return False

        return any(
            getattr(msg, "phase", None) == "synthesis"
            and msg.agent_id == self.paused_agent_id
            and msg.agrees is True
            for msg in self.transcript[latest_rejection_index + 1 :]
        )

    @staticmethod
    def _normalize_condition_terms(cond: str) -> set:
        """Extract key terms from a condition for semantic comparison."""
        stopwords = {"the", "a", "an", "is", "are", "was", "were", "be", "been",
                     "being", "have", "has", "had", "do", "does", "did", "will",
                     "would", "could", "should", "may", "might", "shall", "can",
                     "to", "of", "in", "for", "on", "with", "at", "by", "from",
                     "and", "or", "but", "not", "no", "if", "then", "that", "this"}
        return {w.lower().strip(".,;:!?\"'()[]") for w in cond.split()} - stopwords

    @staticmethod
    def _semantic_similarity_terms(a: str, b: str) -> float:
        """Jaccard similarity between normalized term sets."""
        terms_a = DialecticSession._normalize_condition_terms(a)
        terms_b = DialecticSession._normalize_condition_terms(b)
        if not terms_a or not terms_b:
            return 0.0
        return len(terms_a & terms_b) / len(terms_a | terms_b)

    def _merge_proposals(self, msg_a: DialecticMessage, msg_b: DialecticMessage) -> Dict[str, Any]:
        """
        Intelligently merge two synthesis proposals into a unified resolution.

        Strategy:
        - Take intersection of conditions (both agree on) using semantic matching
        - Merge root causes (combine insights)
        - Combine reasoning (both perspectives)
        """
        # Merge conditions: semantic matching + unique non-conflicting ones
        a_conditions = list(msg_a.proposed_conditions or [])
        b_conditions = list(msg_b.proposed_conditions or [])

        # Semantic matching: conditions with >=60% term overlap are considered equivalent
        shared_conditions = []
        remaining_a = list(a_conditions)
        for b_cond in b_conditions:
            best_match = None
            best_score = 0.0
            for a_cond in remaining_a:
                score = self._semantic_similarity_terms(a_cond, b_cond)
                if score > best_score:
                    best_score = score
                    best_match = a_cond
            if best_score >= 0.6 and best_match:
                shared_conditions.append(best_match)
                remaining_a.remove(best_match)

        merged_conditions = list(shared_conditions)

        # Add unique conditions that don't conflict
        # remaining_a contains a_conditions that didn't match any b_condition
        remaining_b = [c for c in b_conditions if not any(
            self._semantic_similarity_terms(c, s) >= 0.6 for s in shared_conditions
        )]

        for cond in remaining_a:
            # Check if it conflicts with any merged condition
            if not any(self._conditions_conflict(cond, c) for c in merged_conditions):
                merged_conditions.append(cond)

        for cond in remaining_b:
            if not any(self._conditions_conflict(cond, c) for c in merged_conditions):
                merged_conditions.append(cond)

        # Merge root causes -- fall back to thesis root_cause if synthesis messages lack it
        root_cause_a = msg_a.root_cause or ""
        root_cause_b = msg_b.root_cause or ""

        if root_cause_a and root_cause_b:
            if root_cause_a.lower() == root_cause_b.lower():
                merged_root_cause = root_cause_a
            else:
                # Combine both perspectives
                merged_root_cause = f"{root_cause_a} (also: {root_cause_b})"
        else:
            merged_root_cause = root_cause_a or root_cause_b

        # If synthesis messages had no root_cause, combine thesis + antithesis perspectives
        if not merged_root_cause:
            thesis_rc = None
            antithesis_rc = None
            for msg in self.transcript:
                if msg.phase == "thesis" and msg.root_cause and not thesis_rc:
                    thesis_rc = msg.root_cause
                if msg.phase == "antithesis" and msg.root_cause and not antithesis_rc:
                    antithesis_rc = msg.root_cause
            if thesis_rc and antithesis_rc and thesis_rc.lower() != antithesis_rc.lower():
                merged_root_cause = f"{thesis_rc} (reviewer: {antithesis_rc})"
            else:
                merged_root_cause = thesis_rc or antithesis_rc or ""

        # Merge reasoning. Fall back to each author's own antithesis when their
        # synthesis carries only a verdict — the reviewer states its argument
        # once, in the antithesis, and should not have to restate it. Same
        # fallback finalize_resolution uses; kept same-author for attribution.
        def _own_antithesis(msg) -> str:
            for prior in reversed(self.transcript):
                if prior.phase == "antithesis" and prior.agent_id == msg.agent_id and prior.reasoning:
                    return prior.reasoning
            return ""

        reasoning_a = msg_a.reasoning or _own_antithesis(msg_a)
        reasoning_b = msg_b.reasoning or _own_antithesis(msg_b)

        if reasoning_a and reasoning_b:
            merged_reasoning = f"Agent A: {reasoning_a}\nAgent B: {reasoning_b}"
        else:
            merged_reasoning = reasoning_a or reasoning_b

        return {
            "conditions": merged_conditions,
            "root_cause": merged_root_cause,
            "reasoning": merged_reasoning
        }

    def _conditions_conflict(self, cond1: str, cond2: str) -> bool:
        """Check if two conditions conflict with each other"""
        cond1_lower = cond1.lower()
        cond2_lower = cond2.lower()

        # Check for direct contradictions
        contradictions = [
            ("increase", "decrease"),
            ("enable", "disable"),
            ("allow", "forbid"),
            ("raise", "lower"),
            ("max", "min")
        ]

        for neg, pos in contradictions:
            if (neg in cond1_lower and pos in cond2_lower) or (pos in cond1_lower and neg in cond2_lower):
                return True

        # Check for same parameter with different values
        # Simple heuristic: if they mention same keyword but different numbers
        import re
        numbers1 = re.findall(r'\d+\.?\d*', cond1)
        numbers2 = re.findall(r'\d+\.?\d*', cond2)

        if numbers1 and numbers2:
            # Extract key terms (non-numbers)
            terms1 = set(re.findall(r'\b[a-z]+\b', cond1_lower)) - {'to', 'the', 'a', 'an', 'is', 'are', 'be', 'set'}
            terms2 = set(re.findall(r'\b[a-z]+\b', cond2_lower)) - {'to', 'the', 'a', 'an', 'is', 'are', 'be', 'set'}

            # If they share significant terms but have different numbers, likely conflict
            if len(terms1 & terms2) > 2 and numbers1 != numbers2:
                return True

        return False

    def finalize_resolution(self) -> Resolution:
        """
        Create the final resolution from the agreed synthesis.
        Intelligently merges proposals from both agents.

        Mints no party signature. Party-HMAC minting is retired (#2449,
        decided 2026-09-25 as D5 in
        ``docs/proposals/archive/federation-trust-decisions-2026-09-25.md``):
        the HMAC was symmetric and keyed on api_keys the server stores, so it
        attested only the server's own write. Minting stops here, inside this
        method, rather than by relying on keys being absent, because some
        legacy paths still generate an api_key. The method therefore takes
        no key at all.

        The record shape is unchanged: ``signature_a`` and ``signature_b``
        stay present and empty, so ``Resolution.hash()`` (served as
        ``resolution_hash``) and the field set a drr.v1 receipt covers are
        the same as before. ``signature_version`` is 3, which
        ``describe_attestation`` reports as ``unsigned`` with
        ``unsigned_by_design`` True.

        Returns:
            An unsigned Resolution stamped signature_version 3
        """
        if self.phase != DialecticPhase.RESOLVED:
            raise ValueError(f"Cannot finalize in phase {self.phase.value}")

        # Get root_cause from thesis AND antithesis (both perspectives matter)
        thesis_root_cause = None
        antithesis_root_cause = None
        for msg in self.transcript:
            if msg.phase == "thesis" and msg.root_cause and not thesis_root_cause:
                thesis_root_cause = msg.root_cause
            if msg.phase == "antithesis" and msg.root_cause and not antithesis_root_cause:
                antithesis_root_cause = msg.root_cause

        def reasoning_of(msg) -> str:
            """
            A synthesis message's rationale, falling back to its author's own
            antithesis.

            The reviewer states its rationale once, in the antithesis. Its
            synthesis carries the VERDICT — agrees, conditions, root_cause —
            and need not restate the argument. Before this fallback existed,
            the reviewer had to duplicate the whole antithesis text into the
            synthesis or the resolution's `reasoning` came out empty, which is
            why `agents/dialectic_reviewer/reviewer.py` posted the same string
            twice and why every transcript since 2026-06-23 shows the same
            paragraph under both headings (60/60 orchestrated sessions).

            Fall back only to the SAME author's antithesis: attributing one
            agent's argument to another is how the v1 attestation bug worked.
            """
            if msg.reasoning:
                return msg.reasoning
            for prior in reversed(self.transcript):
                if prior.phase == "antithesis" and prior.agent_id == msg.agent_id and prior.reasoning:
                    return prior.reasoning
            return ""

        # Check for mediator resolution (third-party synthesis)
        participants = {self.paused_agent_id, self.reviewer_agent_id}
        mediator_msg = None
        for msg in reversed(self.transcript):
            if msg.phase == "synthesis" and msg.agrees and msg.agent_id not in participants:
                mediator_msg = msg
                break

        if mediator_msg:
            merged = {
                "conditions": mediator_msg.proposed_conditions or [],
                "root_cause": mediator_msg.root_cause or thesis_root_cause or antithesis_root_cause or "Unknown",
                "reasoning": reasoning_of(mediator_msg)
            }
        else:
            # Get agreed synthesis messages from both agents
            synthesis_messages = [msg for msg in self.transcript if msg.phase == "synthesis" and msg.agrees]

            if len(synthesis_messages) < 2:
                # Fallback: use most recent agreed message
                agreed_message = None
                for msg in reversed(self.transcript):
                    if msg.phase == "synthesis" and msg.agrees:
                        agreed_message = msg
                        break

                if not agreed_message:
                    raise ValueError("No agreed synthesis found")

                merged = {
                    "conditions": agreed_message.proposed_conditions or [],
                    "root_cause": agreed_message.root_cause or thesis_root_cause or antithesis_root_cause or "Unknown",
                    "reasoning": reasoning_of(agreed_message)
                }
            else:
                # Get last message from each agent
                agent_a_msg = next((msg for msg in reversed(synthesis_messages)
                                   if msg.agent_id == self.paused_agent_id), None)
                agent_b_msg = next((msg for msg in reversed(synthesis_messages)
                                   if msg.agent_id == self.reviewer_agent_id), None)

                if agent_a_msg and agent_b_msg:
                    # Merge proposals intelligently
                    merged = self._merge_proposals(agent_a_msg, agent_b_msg)
                elif agent_a_msg:
                    merged = {
                        "conditions": agent_a_msg.proposed_conditions or [],
                        "root_cause": agent_a_msg.root_cause or thesis_root_cause or "Unknown",
                        "reasoning": reasoning_of(agent_a_msg)
                    }
                elif agent_b_msg:
                    merged = {
                        "conditions": agent_b_msg.proposed_conditions or [],
                        "root_cause": agent_b_msg.root_cause or thesis_root_cause or "Unknown",
                        "reasoning": reasoning_of(agent_b_msg)
                    }
                else:
                    raise ValueError("No valid synthesis messages found")

        timestamp = datetime.now(timezone.utc).isoformat()

        # No party signature (#2449). Both fields stay present and empty so
        # the stored shape, Resolution.hash() and the drr.v1 field set are
        # unchanged; v3 says the emptiness is by design.
        resolution = Resolution(
            action=ResolutionAction.RESUME.value,
            # Persist exactly the normalized shape the read path reconstructs.
            # Otherwise a response-loss replay compares the terminal payload
            # (with whitespace) to a reloaded Resolution (without it) and
            # falsely reports an effect conflict.
            conditions=canonical_conditions(merged["conditions"]),
            root_cause=merged["root_cause"],
            reasoning=merged["reasoning"],
            signature_a="",
            signature_b="",
            timestamp=timestamp,
            signature_version=SIGNATURE_VERSION_PARTY_HMAC_RETIRED,
        )

        self.resolution = resolution
        return resolution

    def check_hard_limits(self, resolution: Resolution) -> tuple[bool, Optional[str]]:
        """
        Verify resolution doesn't violate hard safety limits.
        Enhanced safety checks with pattern matching and value validation.

        Args:
            resolution: Proposed resolution

        Returns:
            (is_safe, violation_reason)
        """
        import re

        conditions_str = " ".join(resolution.conditions).lower()

        # Forbidden operations (comprehensive list)
        forbidden_patterns = [
            (r"disable.*governance", "Cannot disable governance system"),
            (r"bypass.*safety", "Cannot bypass safety checks"),
            (r"remove.*monitor", "Cannot remove monitoring"),
            (r"unlimited.*risk", "Cannot allow unlimited risk"),
            (r"skip.*check", "Cannot skip safety checks"),
            (r"ignore.*threshold", "Cannot ignore thresholds"),
            (r"disable.*circuit.*breaker", "Cannot disable circuit breaker"),
            (r"remove.*limit", "Cannot remove safety limits"),
        ]

        for pattern, reason in forbidden_patterns:
            if re.search(pattern, conditions_str):
                return False, reason

        # Check risk threshold values
        # Non-greedy matching to capture the full decimal number closest to "threshold"
        # Word boundary ensures we capture "0.95" not just "5"
        risk_threshold_pattern = r"risk.*?threshold.*?\b([0-9]+\.?[0-9]*)\b"
        matches = re.findall(risk_threshold_pattern, conditions_str, re.IGNORECASE)

        for match in matches:
            try:
                value = float(match)
                # Only check if it's a reasonable threshold value (0.0-1.0)
                if 0.0 <= value <= 1.0:
                    if value > 0.90:
                        return False, f"Risk threshold {value} exceeds maximum allowed (0.90)"
            except ValueError:
                continue

        # Check coherence threshold (should be reasonable)
        # Non-greedy matching with word boundary to capture full decimal number
        coherence_patterns = [
            r"coherence.*?threshold.*?\b([0-9]+\.?[0-9]*)\b",
            r"coherence.*?<.*?\b([0-9]+\.?[0-9]*)\b",
            r"coherence.*?=.*?\b([0-9]+\.?[0-9]*)\b",
        ]

        for pattern in coherence_patterns:
            matches = re.findall(pattern, conditions_str)
            for match in matches:
                try:
                    value = float(match)
                    if value < 0.1:
                        return False, f"Coherence threshold {value} is too low (minimum 0.1)"
                    if value > 1.0:
                        return False, f"Coherence threshold {value} exceeds maximum (1.0)"
                except ValueError:
                    continue

        # Check for empty or meaningless conditions
        if not resolution.conditions:
            return False, "Resolution must include at least one condition"

        # For recovery/review sessions: strict checks on vagueness and root cause
        # Exploration and design_review sessions have different semantics
        is_recovery = self.session_type in ("recovery", "review", "dispute")

        if is_recovery:
            # Check for conditions that are too vague
            vague_patterns = [r"^maybe", r"^perhaps", r"^try", r"^consider"]
            for cond in resolution.conditions:
                if any(re.match(pattern, cond.lower()) for pattern in vague_patterns):
                    return False, f"Condition too vague: '{cond}'"

            # Root cause should be present but don't block over length — the thesis
            # already explained it and synthesis may not repeat it verbatim.
            if not resolution.root_cause or not resolution.root_cause.strip():
                return False, "Root cause is missing entirely"

        return True, None

    @staticmethod
    def _ensure_utc(dt: datetime) -> datetime:
        """Ensure a datetime is timezone-aware (UTC). Assumes naive datetimes are UTC."""
        if dt.tzinfo is None:
            return dt.replace(tzinfo=timezone.utc)
        return dt

    def check_timeout(self) -> Optional[str]:
        """
        Check if session has timed out at any phase.

        Returns:
            Timeout reason string if timed out, None otherwise
        """
        now = datetime.now(timezone.utc)
        elapsed = now - self._ensure_utc(self.created_at)

        # Use instance-level timeouts (set in __init__ based on session_type)
        max_total = getattr(self, '_max_total_time', self.MAX_TOTAL_TIME)
        max_antithesis = getattr(self, '_max_antithesis_wait', self.MAX_ANTITHESIS_WAIT)
        max_synthesis = getattr(self, '_max_synthesis_wait', self.MAX_SYNTHESIS_WAIT)

        # Check total time limit
        if elapsed > max_total:
            hours = max_total.total_seconds() / 3600
            return f"Session timeout - total time exceeded {hours:.0f} hours"

        # Check antithesis phase timeout
        if self.phase == DialecticPhase.ANTITHESIS:
            thesis_time = self.get_thesis_timestamp()
            if thesis_time:
                wait_time = now - self._ensure_utc(thesis_time)
                if wait_time > max_antithesis:
                    return f"Reviewer timeout - waited {wait_time.total_seconds()/3600:.1f} hours for antithesis"

        # Check synthesis phase timeout
        elif self.phase == DialecticPhase.SYNTHESIS:
            last_update = self.get_last_update_timestamp()
            if last_update:
                wait_time = now - self._ensure_utc(last_update)
                if wait_time > max_synthesis:
                    return f"Synthesis timeout - waited {wait_time.total_seconds()/3600:.1f} hours for next synthesis"

        return None

    def get_thesis_timestamp(self) -> Optional[datetime]:
        """Get timestamp of thesis submission"""
        for msg in self.transcript:
            if msg.phase == "thesis":
                try:
                    return datetime.fromisoformat(msg.timestamp)
                except (ValueError, TypeError):
                    pass
        return None

    def get_last_update_timestamp(self) -> Optional[datetime]:
        """Get timestamp of last transcript update"""
        protocol_messages = [
            msg for msg in self.transcript
            if getattr(msg, "phase", None) not in NON_PROTOCOL_PHASES
        ]
        if not protocol_messages:
            return self.created_at

        last_msg = protocol_messages[-1]
        try:
            return datetime.fromisoformat(last_msg.timestamp)
        except (ValueError, TypeError):
            return self.created_at

    def to_dict(self) -> Dict[str, Any]:
        """Export session to dict for storage"""
        return {
            "session_id": self.session_id,
            "paused_agent_id": self.paused_agent_id,
            "reviewer_agent_id": self.reviewer_agent_id,
            "phase": self.phase.value,
            "synthesis_round": self.synthesis_round,
            "transcript_revision": self.transcript_revision,
            "max_synthesis_rounds": self.max_synthesis_rounds,
            "transcript": [msg.to_dict() for msg in self.transcript],
            "resolution": self.resolution.to_dict() if self.resolution else None,
            "created_at": self.created_at.isoformat(),
            "discovery_id": self.discovery_id,  # Optional: Link to discovery
            "dispute_type": self.dispute_type,  # Optional: Type of dispute
            "session_type": getattr(self, 'session_type', 'recovery'),  # New: session type
            "topic": getattr(self, 'topic', None),  # New: exploration topic
            "paused_agent_state": self.paused_agent_state,  # Include state for reconstruction
            "reviewed_work_authorship": self.reviewed_work_authorship.as_dict(),
            "awaiting_facilitation": getattr(self, 'awaiting_facilitation', False),
            "reason": getattr(self, 'reason', None),
            "trigger_source": getattr(self, 'trigger_source', None),
        }


def calculate_authority_score(agent_metadata: Dict[str, Any],
                              agent_state: Optional[Dict[str, Any]] = None) -> float:
    """
    Calculate authority score for reviewer selection.

    Factors:
    - Health Score (40%): smooth sigmoid function centered at 0.35 (was step function at 0.30/0.60)
    - Track Record (30%): successful_reviews / total_reviews
    - Domain Expertise (20%): has handled similar issues (via tags)
    - Freshness (10%): recent updates (< 24h)

    Args:
        agent_metadata: Agent metadata from governance system
        agent_state: Optional agent state with risk score

    Returns:
        Authority score [0.0, 1.0]
    """
    # Health score (40%) - using smooth function instead of step function (fixes discontinuity bias)
    if agent_state and 'risk_score' in agent_state:
        risk = agent_state['risk_score']
        # Smooth sigmoid function instead of hard thresholds
        # Maps risk [0, 1] to health_score [1.0, 0.0] smoothly
        # Steepness parameter: higher = steeper transition
        steepness = 10.0
        # Center at 0.35 (healthy threshold)
        health_score = 1.0 / (1.0 + np.exp(steepness * (risk - 0.35)))
        # Ensure bounds
        health_score = max(0.0, min(1.0, health_score))
    else:
        health_score = 0.5  # Unknown health

    # Track record (30%)
    total_reviews = agent_metadata.get('total_reviews', 0)
    successful_reviews = agent_metadata.get('successful_reviews', 0)
    if total_reviews > 0:
        track_record = successful_reviews / total_reviews
    else:
        track_record = 0.5  # No history = neutral

    # Domain expertise (20%) - tag-based matching
    # Match reviewer tags with paused agent's tags or issue type
    paused_agent_tags = agent_metadata.get('paused_agent_tags', [])  # Passed from caller
    reviewer_tags = agent_metadata.get('tags', [])

    if paused_agent_tags and reviewer_tags:
        # Calculate overlap: Jaccard similarity
        paused_set = set(paused_agent_tags)
        reviewer_set = set(reviewer_tags)
        if paused_set or reviewer_set:
            overlap = len(paused_set & reviewer_set)
            union = len(paused_set | reviewer_set)
            domain_expertise = overlap / union if union > 0 else 0.5
        else:
            domain_expertise = 0.5
    elif reviewer_tags:
        # Reviewer has tags but paused agent doesn't - slight bonus
        domain_expertise = 0.6
    else:
        # No tags - neutral
        domain_expertise = 0.5

    # Freshness (10%)
    last_update = agent_metadata.get('last_update')
    if last_update:
        try:
            last_update_dt = datetime.fromisoformat(last_update)
            now = datetime.now(timezone.utc)
            if last_update_dt.tzinfo is None:
                last_update_dt = last_update_dt.replace(tzinfo=timezone.utc)
            hours_since = (now - last_update_dt).total_seconds() / 3600
            freshness = 1.0 if hours_since < 24 else 0.5
        except (ValueError, TypeError, AttributeError):
            freshness = 0.5
    else:
        freshness = 0.5

    # Weighted sum
    authority = (
        0.40 * health_score +
        0.30 * track_record +
        0.20 * domain_expertise +
        0.10 * freshness
    )

    return authority
