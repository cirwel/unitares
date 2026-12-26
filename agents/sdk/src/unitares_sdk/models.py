"""Pydantic response models for governance tool results."""

import json
from typing import Any, Literal

from pydantic import AliasChoices, BaseModel, ConfigDict, Field


class _GovModel(BaseModel):
    """Base model with extra="ignore" so unknown server fields don't break parsing."""

    model_config = ConfigDict(extra="ignore")


class OnboardResult(_GovModel):
    success: bool
    client_session_id: str
    uuid: str | None = None
    continuity_token: str | None = None
    continuity_token_supported: bool = False
    is_new: bool = False
    verdict: str = "proceed"
    guidance: str | None = None
    session_resolution_source: str | None = None
    welcome: str | None = None
    # Present on a fresh mint that supplied a name. Reports whether the name
    # was on the deployment's UNITARES_RESIDENTS roster and which tags were
    # actually granted — the only point at which privileged resident tags can
    # be obtained. Absent on older servers, hence the default.
    resident_registration: dict | None = None


class IdentityResult(_GovModel):
    client_session_id: str
    uuid: str
    continuity_token: str | None = None
    # Set when the session maps to an archived agent, which identity() does
    # not resume (it answers with a warning and resumed=False).
    archived: bool | None = None
    resolution_source: str | None = Field(
        default=None,
        validation_alias=AliasChoices("resolution_source", "session_resolution_source"),
    )


class CheckinResult(_GovModel):
    success: bool
    verdict: str  # proceed/guide/pause/reject
    guidance: str | None = None
    margin: str | None = None
    coherence: float | None = None
    risk: float | None = None
    metrics: dict | None = None


class CheckinReplay(_GovModel):
    """Acknowledgement of a previously accepted checkpoint. No assessment was repeated."""

    success: Literal[True]
    checkpoint: dict[str, Any]
    next_action: str | None = None
    message: str | None = None


class CheckinRecorded(_GovModel):
    """A check-in the server recorded without assessing it (``assessor: "none"``).

    There is no verdict, because none was made: a server that runs no assessor
    records the checkpoint and returns a receipt. Treating that as ``proceed``
    would report an approval nobody gave.
    """

    success: Literal[True]
    assessor: Literal["none"]
    checkpoint: dict[str, Any]
    prediction_id: str | None = None
    next_action: str | None = None
    message: str | None = None
    warnings: list[Any] | None = None


class NoteResult(_GovModel):
    success: bool
    discovery_id: str | None = None


class SearchResult(_GovModel):
    success: bool = True
    error: str | None = None
    results: list[dict] = Field(default_factory=list)


class AuditResult(_GovModel):
    success: bool
    results: list[dict] = Field(default_factory=list)
    # Server returns audit data under `audit` at the top level, not `results`.
    # Kept `results` above for backwards compatibility; new consumers should
    # read buckets/top_stale from `audit`.
    audit: dict | None = None
    error: str | None = None


class CleanupResult(_GovModel):
    success: bool
    cleaned: int = 0
    # Server wraps detail under `cleanup_result`; `cleaned` stays 0 without
    # this field because the wire shape uses different counter names
    # (discoveries_archived, ephemeral_archived, discoveries_deleted).
    cleanup_result: dict | None = None

    @property
    def cleaned_total(self) -> int:
        """Sum of all archive/delete counters from the server's cleanup_result."""
        if not isinstance(self.cleanup_result, dict):
            return self.cleaned
        return (
            self.cleanup_result.get("discoveries_archived", 0)
            + self.cleanup_result.get("ephemeral_archived", 0)
            + self.cleanup_result.get("discoveries_deleted", 0)
        )


class ArchiveResult(_GovModel):
    success: bool
    archived: int = 0
    # Server returns `archived_count`, not `archived`. Keep both so older
    # callers don't break while new code reads archived_count directly.
    archived_count: int = 0
    would_archive_count: int = 0
    would_archive_agents: list[dict] = Field(default_factory=list)
    dry_run: bool = False


class RecoveryResult(_GovModel):
    success: bool
    action_taken: str | None = None


class MetricsResult(_GovModel):
    """A governance-state read (``get_metrics``).

    Resolved by ``_metrics_fields.resolve_metrics_fields``, because the
    ``check_working_state`` envelope carries the reading in ``state_summary``
    and ``action_summary`` and has no ``metrics`` key. Until then ``metrics``
    was always ``{}``. It now holds the reading as scalars (E, I, S, V,
    coherence, risk_score, verdict, primary_eisv_source, whichever the
    response carries); the other fields are added and default to ``None``.
    """

    success: bool
    metrics: dict = Field(default_factory=dict)
    verdict: str | None = None
    # Effective action: proceed or pause. The raw inferred recommendation is
    # separate in the full response. With no decision to report this is
    # "uninitialized" (no check-in yet) or "unbound" (no identity on the call).
    action: str | None = None
    coherence: float | None = None
    risk: float | None = None


class InferenceHost(_GovModel):
    host_id: str
    display_name: str | None = None
    provider_kind: str | None = None
    transport: str | None = None
    configured: bool | None = None
    available: bool | None = None
    privacy_class: str | None = None
    cost_class: str | None = None
    accountability_class: str | None = None
    capabilities: list[str] = Field(default_factory=list)
    models: list[str] = Field(default_factory=list)
    implementation_status: str | None = None
    notes: str | None = None
    # Tools that will accept this host as a `host_id` argument. Empty = the host
    # is registered but no tool takes it. `_GovModel` is extra="ignore", so
    # omitting this field would silently drop the one signal a caller needs to
    # pick a host — and drop it toward "looks usable", which is the wrong way to
    # fail. Server-side source: mcp_handlers/support/inference_registry.py.
    accepts_host_id_from: list[str] = Field(default_factory=list)
    # The optional service this host needs beyond the default install (the
    # subscription-CLI adapters say "agent_orchestrator"), or None. Declared
    # for the same reason as accepts_host_id_from: dropped, an extension host
    # reads like a default-install host.
    extension: str | None = None


class InferenceProvenance(_GovModel):
    schema_name: str | None = Field(
        default=None,
        validation_alias="schema",
        serialization_alias="schema",
    )
    host_id: str | None = None
    provider_kind: str | None = None
    transport: str | None = None
    model_used: str | None = None
    models_used: list[str] = Field(default_factory=list)
    model_requested: str | None = None
    task_type: str | None = None
    privacy_class: str | None = None
    cost_class: str | None = None
    accountability_class: str | None = None
    requesting_agent_uuid: str | None = None
    latency_ms: int | None = None
    tokens_used: int | None = None
    provider_usage: dict = Field(default_factory=dict)
    provider_model_usage: dict = Field(default_factory=dict)
    cost_usd: float | None = None
    energy_cost: float | None = None
    prompt_hash: str | None = None
    response_hash: str | None = None
    finish_reason: str | None = None
    configured_by: str | None = None
    orchestrator_execution_id: str | None = None
    orchestrator_agent_id: str | None = None
    warnings: list[str] = Field(default_factory=list)


class InferenceHostsResult(_GovModel):
    success: bool
    schema_name: str | None = Field(
        default=None,
        validation_alias="schema",
        serialization_alias="schema",
    )
    hosts: list[InferenceHost] = Field(default_factory=list)
    count: int = 0
    # Disclosed by the discovery reads: calling a host has its own identity
    # gate. _GovModel is extra="ignore", so an undeclared field vanishes —
    # and vanishes toward "no gate", which is the wrong way to fail.
    invocation: dict | None = None
    # Optional services keyed by name (for example "agent_orchestrator"), each
    # with configured, host_ids, serves and note: whether this server has the
    # extension that some listed hosts need.
    extensions: dict | None = None
    error: str | None = None


class InferenceHostResult(_GovModel):
    success: bool
    schema_name: str | None = Field(
        default=None,
        validation_alias="schema",
        serialization_alias="schema",
    )
    host: InferenceHost | None = None
    # See InferenceHostsResult.invocation.
    invocation: dict | None = None
    error: str | None = None


class ModelResult(_GovModel):
    success: bool
    response: str | None = None
    model_used: str | None = None
    tokens_used: int | None = None
    energy_cost: float | None = None
    routed_via: str | None = None
    task_type: str | None = None
    inference: InferenceProvenance | None = None


def _host_ids_list(value: Any) -> list:
    """consult's host_ids as a list: JSON text is parsed, a lone id wrapped."""
    if isinstance(value, str):
        if value.lstrip().startswith("["):
            try:
                parsed = json.loads(value)
            except ValueError:
                return [value]
            return parsed if isinstance(parsed, list) else [value]
        return [value]
    return list(value)


class ConsultResult(_GovModel):
    """consult's successful response. ``advice`` is the model's text, never a
    governed verdict. A refusal raises GovernanceToolRefused in call_tool and
    never reaches this model.

    A consult of several models (``host_ids``) has no top-level ``advice``: each host's answer,
    consultation id and record are in ``members``, and ``answered`` of
    ``asked`` hosts replied (``status`` partial when some did not).
    """

    success: bool
    advice: str | None = None
    status: str | None = None
    consultation_id: str | None = None
    family: str | None = None
    message: str | None = None
    authority: dict | None = None
    delivery: dict | None = None
    completion: dict | None = None
    record: dict | None = None
    diagnostics: dict | None = None
    council_id: str | None = None
    answered: int | None = None
    asked: int | None = None
    members: list[dict] = Field(default_factory=list)


class DelegatedInferenceResult(_GovModel):
    success: bool
    response: str | None = None
    model_used: str | None = None
    models_used: list[str] = Field(default_factory=list)
    tokens_used: int | None = None
    energy_cost: float | None = None
    routed_via: str | None = None
    task_type: str | None = None
    inference: InferenceProvenance | None = None
