"""Single strongly-typed LangGraph state schema for Saudade Agent v2."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Annotated, Any

from langchain_core.messages import AnyMessage
from langgraph.graph.message import add_messages
from typing_extensions import TypedDict


class RiskTier(StrEnum):
    """Three-tier action execution policy (ADR-0040)."""

    TIER_0_READ = "tier_0_read"
    TIER_1_LOW_WRITE = "tier_1_low_write"
    TIER_2_HIGH_WRITE = "tier_2_high_write"


class Role(StrEnum):
    """Canonical caller roles matching Rust `src/authz.rs`."""

    VISITOR = "visitor"
    USER = "user"
    ZAKO = "zako"
    ADMIN = "admin"
    SUPERADMIN = "superadmin"

    @property
    def is_admin(self) -> bool:
        return self in {Role.ADMIN, Role.SUPERADMIN}

    @property
    def is_authenticated(self) -> bool:
        return self is not Role.VISITOR


@dataclass(frozen=True)
class CallerIdentity:
    """Verified caller identity derived exclusively from Rust host assertions."""

    uid: int
    role: Role
    delegation_token: str = ""
    conversation_id: int = 0

    @classmethod
    def from_claims(
        cls,
        *,
        uid: int,
        role: str | None,
        delegation_token: str = "",
        conversation_id: int = 0,
    ) -> CallerIdentity:
        try:
            parsed_role = Role(role) if role else Role.VISITOR
        except ValueError:
            parsed_role = Role.VISITOR
        return cls(
            uid=uid,
            role=parsed_role,
            delegation_token=delegation_token,
            conversation_id=conversation_id,
        )

    @property
    def thread_id(self) -> str:
        """Stable LangGraph checkpointer thread key aligned with Rust conversation_id."""
        return f"u{self.uid}:c{self.conversation_id}"


class AgentState(TypedDict, total=False):
    """Single source of truth persisted by LangGraph AsyncPostgresSaver."""

    messages: Annotated[list[AnyMessage], add_messages]
    summary: str
    client_actions: list[dict[str, Any]]
