from typing import ClassVar, Literal, Mapping, Optional, Tuple

from pydantic import Field

from .mixins import AgentIdentityMixin


class AgentMailParams(AgentIdentityMixin):
    """Parameters for agent_mail"""
    ACTION_FIELDS: ClassVar[Mapping[str, Tuple[str, ...]]] = {
        "list": ("route", "unread", "include_external", "query", "limit"),
        "read": ("message_id", "max_chars"),
    }
    ACTION_REQUIRED_FIELDS: ClassVar[Mapping[str, Tuple[str, ...]]] = {
        "read": ("message_id",),
    }
    action: Literal["list", "read"] = Field("list", description="list (newest first, no bodies) or read (one message)")
    route: Optional[str] = Field(
        None, min_length=1, max_length=320,
        description="list: only mail to this local part, e.g. hf (an address is matched by its local part)",
    )
    unread: bool = Field(False, description="list: only messages nobody has acknowledged")
    include_external: bool = Field(
        False, description="list: include unverified senders (EXTERNAL), which are left out by default",
    )
    query: Optional[str] = Field(
        None, min_length=1, max_length=40, description="list: text in the subject, sender or body (up to 40 bytes)",
    )
    limit: int = Field(20, ge=1, le=100, description="list: messages to return")
    message_id: Optional[str] = Field(
        None, min_length=1, max_length=128, description="read: the id list returned",
    )
    max_chars: int = Field(20000, ge=1000, le=250000, description="read: body characters to return")
