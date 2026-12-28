from typing import ClassVar, List, Literal, Mapping, Optional, Tuple

from pydantic import Field

from .mixins import AgentIdentityMixin


class FileClaimParams(AgentIdentityMixin):
    """Parameters for file_claim"""
    ACTION_FIELDS: ClassVar[Mapping[str, Tuple[str, ...]]] = {
        "check": ("paths", "work"),
        "claim": ("paths", "reason", "work", "ttl_minutes", "override"),
        "release": ("paths", "all"),
    }
    action: Literal["check", "claim", "release"] = Field("check", description="check (who has what), claim, or release")
    paths: Optional[List[str]] = Field(None, max_length=50, description="Absolute file paths where you edit")
    reason: Optional[str] = Field(None, max_length=300, description="claim: what you are changing, for others to read")
    work: Optional[str] = Field(None, max_length=120, description="Label for related claims, e.g. a PR")
    ttl_minutes: int = Field(30, ge=1, le=240, description="claim: minutes it lasts")
    override: bool = Field(False, description="claim: end another agent's claim; recorded")
    all: bool = Field(False, description="release: all of this session's claims")
