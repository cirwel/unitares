from typing import Any, ClassVar, List, Literal, Mapping, Optional, Tuple, Union
from pydantic import Field, model_validator
from .mixins import AgentIdentityMixin


def _coerce_optional_bool(value):
    if isinstance(value, str):
        return value.lower() in ('true', '1', 'yes')
    return value


def _coerce_optional_int(value):
    if isinstance(value, str):
        try:
            return int(value)
        except ValueError:
            return value
    return value


class ListAgentOptionsMixin:
    lite: Union[bool, str, None] = Field(
        default=True,
        description="LITE MODE: Use lite=true for minimal response (~1KB vs ~15KB)."
    )
    grouped: Union[bool, str] = Field(
        default=True,
        description="Group returned agents by lifecycle status in full mode."
    )
    include_metrics: Union[bool, str] = Field(
        default=True,
        description="Include governance metrics and health status in full mode."
    )
    loaded_only: Union[bool, str] = Field(
        default=False,
        description="Only include agents whose monitors are already loaded in memory."
    )
    summary_only: Union[bool, str] = Field(
        default=False,
        description="Return only summary counts instead of agent rows."
    )
    standardized: Union[bool, str] = Field(
        default=True,
        description="Include standardized response fields."
    )
    include_test_agents: Union[bool, str] = Field(
        default=False,
        description="Include test/pytest agents; filtered out by default."
    )
    named_only: Union[bool, str, None] = Field(
        default=None,
        description="If true, include only labeled agents. If omitted, compact mode hides ghosts."
    )
    status_filter: str = Field(
        default="active",
        description="Lifecycle status filter: active, waiting_input, paused, archived, deleted, unknown, or all."
    )
    min_updates: Union[int, str] = Field(
        default=0,
        description="Minimum total update/check-in count."
    )
    # The two defaults below belong to the lite list, which is what a bare
    # agent(action='list') runs: it answers with 20 agents active in the last
    # 7 days, not the fleet. The response says so (shown / matching /
    # total_all / filter); until 2026-11-26 these descriptions did not, so the
    # schema read as an unbounded listing.
    recent_days: Optional[Union[int, str]] = Field(
        default=None,
        description=(
            "Only include agents active in the last N days. Omitted: 7 in "
            "lite mode (the default), no window with lite=false. Use 0 for all."
        ),
        json_schema_extra={
            "brief": "Active in the last N days. Default 7 (lite), none (lite=false); 0 for all."
        },
    )
    limit: Optional[Union[int, str]] = Field(
        default=None,
        description=(
            "Maximum number of agents to return; one response carries at "
            "most 100. Omitted: 20 in lite mode (the default), 100 with "
            "lite=false. Passing limit without lite=true switches the call "
            "to full mode."
        ),
        json_schema_extra={
            "brief": "Max agents; a response carries at most 100. Default 20 (lite), 100 (lite=false)."
        },
    )
    offset: Union[int, str] = Field(
        default=0,
        description="Pagination offset for full-mode responses."
    )

    @model_validator(mode='after')
    def coerce_list_options(self):
        provided_fields = set(getattr(self, 'model_fields_set', set()))
        for field in (
            'lite',
            'grouped',
            'include_metrics',
            'loaded_only',
            'summary_only',
            'standardized',
            'include_test_agents',
            'named_only',
        ):
            setattr(self, field, _coerce_optional_bool(getattr(self, field)))
        for field in ('min_updates', 'recent_days', 'limit', 'offset'):
            setattr(self, field, _coerce_optional_int(getattr(self, field)))
        if 'lite' not in provided_fields:
            advanced_requested = (
                ('include_metrics' in provided_fields and self.include_metrics is True)
                or ('limit' in provided_fields and self.limit is not None)
                or ('offset' in provided_fields and self.offset is not None)
                or (
                    'status_filter' in provided_fields
                    and self.status_filter not in (None, 'active')
                )
                or (
                    'include_test_agents' in provided_fields
                    and self.include_test_agents is True
                )
                or ('summary_only' in provided_fields and self.summary_only is True)
                or ('grouped' in provided_fields and self.grouped is False)
            )
            if advanced_requested:
                self.lite = False
        return self


class ListAgentsParams(ListAgentOptionsMixin, AgentIdentityMixin):
    """
    List all agents currently being monitored with lifecycle metadata and health status
    """
    pass


class GetAgentMetadataParams(AgentIdentityMixin):
    """
    Get complete metadata for an agent including lifecycle events, current state, and computed fields.
    """
    target_agent: Optional[str] = Field(
        default=None,
        description="Optional UUID or label of agent to look up."
    )


class UpdateAgentMetadataParams(AgentIdentityMixin):
    """
    Update agent tags and notes.
    """
    action: Literal["add_tag", "remove_tag", "set_purpose", "add_note"] = Field(
        ..., description="The update action to perform."
    )
    tag: Optional[str] = Field(
        default=None,
        description="Tag name (for add_tag/remove_tag actions)."
    )
    purpose: Optional[str] = Field(
        default=None,
        description="Purpose string (for set_purpose action)."
    )
    note: Optional[str] = Field(
        default=None,
        description="Note string (for add_note action)."
    )


class ArchiveAgentParams(AgentIdentityMixin):
    """
    Archive an agent for long-term storage.
    """
    target_agent: str = Field(
        ..., description="UUID or label of agent to archive."
    )
    force: Union[bool, str, None] = Field(
        default=False,
        description="Archive even if the agent looks live (running process, recent activity, or declared causal lineage). Default false refuses such archives."
    )


class ResumeAgentParams(AgentIdentityMixin):
    """
    Resume a paused/stuck agent from the dashboard.
    """
    target_agent: str = Field(
        ..., description="UUID or label of agent to resume."
    )


class DeleteAgentParams(AgentIdentityMixin):
    """
    Delete agent and archive data.
    """
    target_agent: str = Field(
        ..., description="UUID or label of agent to delete."
    )
    confirm: bool = Field(
        ..., description="Must be true to confirm deletion."
    )


class ArchiveOldTestAgentsParams(AgentIdentityMixin):
    """
    Archive stale agents.
    """
    include_all: Union[bool, str, None] = Field(
        default=False,
        description="If true, archives all inactive agents regardless of naming pattern."
    )
    max_age_days: Union[int, str, None] = Field(
        default=3,
        description="Agents inactive for this many days will be archived (default: 3)."
    )
    dry_run: Union[bool, str, None] = Field(
        default=True,
        description="If true (default), returns what WOULD be archived without taking action. Pass false to execute."
    )

    @model_validator(mode='after')
    def coerce_booleans(self):
        if isinstance(self.include_all, str):
            self.include_all = self.include_all.lower() in ('true', '1', 'yes')
        if isinstance(self.dry_run, str):
            self.dry_run = self.dry_run.lower() in ('true', '1', 'yes')
        if isinstance(self.max_age_days, str):
            try:
                self.max_age_days = int(self.max_age_days)
            except ValueError:
                self.max_age_days = 3
        return self


class ArchiveOrphanAgentsParams(AgentIdentityMixin):
    """
    Aggressively archive orphan agents to prevent proliferation.
    """
    dry_run: Union[bool, str, None] = Field(
        default=True,
        description="If true (default), returns what WOULD be archived without taking action."
    )
    max_age_hours: Union[int, str, None] = Field(
        default=6,
        description="Agents inactive for this many hours will be evaluated (default: 6)."
    )
    max_updates: Union[int, str, None] = Field(
        default=3,
        description="Agents with this many updates or fewer will be evaluated (default: 3)."
    )

    @model_validator(mode='after')
    def coerce_booleans(self):
        if isinstance(self.dry_run, str):
            self.dry_run = self.dry_run.lower() in ('true', '1', 'yes')
        
        if isinstance(self.max_age_hours, str):
            try:
                self.max_age_hours = int(self.max_age_hours)
            except ValueError:
                self.max_age_hours = 6

        if isinstance(self.max_updates, str):
            try:
                self.max_updates = int(self.max_updates)
            except ValueError:
                self.max_updates = 3
        return self


class MarkResponseCompleteParams(AgentIdentityMixin):
    """
    Mark agent as having completed response, waiting for input.
    """
    pass


class SelfRecoveryReviewParams(AgentIdentityMixin):
    """
    Self-reflection recovery - lightweight alternative to dialectic.
    """
    reflection: str = Field(
        ..., description="Agent's reflection on what went wrong and how to fix it."
    )
    proposed_conditions: Optional[List[str]] = Field(
        default_factory=list,
        description="Conditions for resuming (e.g., 'reduce complexity', 'take breaks')."
    )
    root_cause: Optional[str] = Field(
        default=None,
        description="Agent's understanding of root cause."
    )


class DetectStuckAgentsParams(AgentIdentityMixin):
    """
    Detect agents that are stuck.
    """
    critical_margin_timeout_minutes: float = Field(
        5, ge=0, description="Critical margin timeout in minutes."
    )
    tight_margin_timeout_minutes: float = Field(
        15, ge=0, description="Tight margin timeout in minutes. The detector also applies a 60-minute floor."
    )
    min_updates: int = Field(1, ge=0, description="Minimum updates for inclusion in the sweep.")
    timeout_minutes: Union[int, float, str, None] = Field(
        default=15,
        description="Ignored legacy input. Use critical_margin_timeout_minutes and tight_margin_timeout_minutes."
    )
    auto_resolve: Union[bool, str, None] = Field(
        default=False,
        description="Ignored legacy input. This flag never requests recovery."
    )
    
    @model_validator(mode='after')
    def coerce_types(self):
        if isinstance(self.timeout_minutes, str):
            try:
                self.timeout_minutes = float(self.timeout_minutes)
            except ValueError:
                self.timeout_minutes = 15.0
        if isinstance(self.auto_resolve, str):
            self.auto_resolve = self.auto_resolve.lower() in ('true', '1', 'yes')
        return self


class PingAgentParams(AgentIdentityMixin):
    """
    Ping an agent to check if it's responsive/alive.
    """
    target_agent: str = Field(
        ..., description="UUID or label of agent to ping."
    )

class AgentParams(ListAgentOptionsMixin, AgentIdentityMixin):
    """Parameters for agent"""
    # Which of these flat parameters each action uses. The wire schema stays
    # flat (the MCP wrapper builds its argument model from top-level
    # properties), so this is the only machine-readable statement of the
    # per-action contract; describe_tool(action=...) serves it and
    # tests/test_router_action_fields.py holds it to the routing table.
    # Identity and session parameters are common to every action and are
    # not repeated here (schemas/router_actions.COMMON_ROUTER_FIELDS), with
    # one exception: agent_id names the TARGET on get, archive, resume and
    # delete, so those actions declare it and describe_tool's lite view shows
    # it. update writes only the caller's own record, and list and
    # release_presence take no target.
    ACTION_FIELDS: ClassVar[Mapping[str, Tuple[str, ...]]] = {
        "list": (
                "limit", "offset", "lite", "grouped", "summary_only",
                "named_only", "status_filter", "recent_days", "min_updates",
                "loaded_only", "include_metrics", "include_test_agents",
                "standardized",
        ),
        "get": (
                "agent_id", "lite",
        ),
        "update": (
                "tags", "notes",
        ),
        "archive": (
                "agent_id", "force",
        ),
        "resume": (
                "agent_id",
        ),
        "delete": (
                "agent_id", "confirm",
        ),
        "release_presence": (),
    }
    # What an action refuses to run without, which the flat wire schema cannot
    # mark required for one action (see KnowledgeParams.ACTION_REQUIRED_FIELDS).
    # archive and delete never default the target to the caller: dispatch does
    # not inject the session's id for them, and the handlers refuse a call with
    # no agent_id, with one that is not a UUID (a label or public id), or with a
    # UUID that does not resolve to exactly that agent (lifecycle/mutation.py,
    # _require_named_target). delete also refuses without confirm=true.
    ACTION_REQUIRED_FIELDS: ClassVar[Mapping[str, Tuple[str, ...]]] = {
        "archive": ("agent_id",),
        "delete": ("agent_id", "confirm"),
    }
    action: Literal["list", "get", "update", "archive", "resume", "delete", "release_presence"] = Field(..., description="Operation to perform (alias: op)")
    op: Optional[Literal["list", "get", "update", "archive", "resume", "delete", "release_presence"]] = Field(None, description="Alias for action. Use action or op.")
    agent_id: Optional[str] = Field(
        None,
        description=(
            "Target agent's UUID. Required for archive and delete, which take "
            "only a UUID (labels and public ids are shared) and never default "
            "to your own agent; get and resume default to you, and update "
            "changes only your own record."
        ),
        json_schema_extra={
            "brief": "Target agent's UUID; required for archive and delete, which never default to you."
        },
    )
    tags: Optional[List[Any]] = Field(None, description="Tags to set (for action=update)")
    notes: Optional[str] = Field(None, description="Notes to set (for action=update)")
    confirm: Optional[bool] = Field(None, description="Confirm deletion (for action=delete)")
    force: Optional[Union[bool, str]] = Field(None, description="For action=archive: archive even if the agent looks live (running process, recent activity, or declared causal lineage).")


class SelfRecoveryParams(AgentIdentityMixin):
    """Parameters for self_recovery"""
    # Which of these flat parameters each action uses. The wire schema stays
    # flat (the MCP wrapper builds its argument model from top-level
    # properties), so this is the only machine-readable statement of the
    # per-action contract; describe_tool(action=...) serves it and
    # tests/test_router_action_fields.py holds it to the routing table.
    # Identity and session parameters are common to every action and are
    # not repeated here (schemas/router_actions.COMMON_ROUTER_FIELDS).
    ACTION_FIELDS: ClassVar[Mapping[str, Tuple[str, ...]]] = {
        "check": (),
        "quick": (
                "reason",
        ),
        "review": (
                "reflection", "conditions",
        ),
    }
    action: Literal["check", "quick", "review"] = Field("check", description="Recovery action: check (diagnose), quick (fast resume), review (with reflection)")
    reflection: Optional[str] = Field(None, description="What happened and what you learned (20+ chars; required for review)")
    conditions: Optional[List[Any]] = Field(None, description="Conditions to follow after resuming (optional for review)")
    reason: Optional[str] = Field(None, description="Brief reason (optional for action=quick)")


class OperatorResumeAgentParams(AgentIdentityMixin):
    """Parameters for operator_resume_agent"""
    target_agent_id: str = Field(..., description="UUID of the agent to resume (target, not caller)")
    reason: str = Field(..., description="Operator's reason for override")

