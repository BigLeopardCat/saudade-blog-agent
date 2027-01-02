"""Single strongly-typed LangGraph state schema for Saudade Agent v2."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import TYPE_CHECKING, Annotated, Any, Literal
from zoneinfo import ZoneInfo

from langchain_core.messages import AnyMessage
from langchain_core.runnables import RunnableConfig
from langgraph.graph.message import add_messages
from langgraph.runtime import get_runtime
from typing_extensions import TypedDict

if TYPE_CHECKING:
    from agent.v2.policy import ApprovalPolicy

_SHANGHAI = ZoneInfo("Asia/Shanghai")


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
    client_actions: list[dict[str, Any]]


@dataclass(frozen=True)
class RunContext:
    """Ephemeral per-run context injected via LangGraph `context_schema`.

    Credentials placed here are never serialized into LangGraph checkpoint metadata.
    """

    uid: int = 0
    role: Role = Role.VISITOR
    delegation_token: str = ""
    conversation_id: int = 0
    trace_id: str = ""
    actor_kind: Literal["user", "steward"] = "user"
    page_context: Mapping[str, Any] | None = None
    chat_quota: Mapping[str, Any] | None = None
    admin_memories: tuple[str, ...] = ()
    user_memories: tuple[str, ...] = ()
    site_directives: tuple[str, ...] = ()
    escalation_receipts: tuple[str, ...] = ()
    injected_escalation_ids: tuple[int, ...] = ()
    approval_policy: ApprovalPolicy | None = None
    query_preview: str = ""
    now: datetime | None = None

    @classmethod
    def from_caller(
        cls,
        caller: CallerIdentity,
        *,
        trace_id: str = "",
        actor_kind: Literal["user", "steward"] = "user",
        page_context: Mapping[str, Any] | None = None,
        chat_quota: Mapping[str, Any] | None = None,
        admin_memories: tuple[str, ...] = (),
        user_memories: tuple[str, ...] = (),
        site_directives: tuple[str, ...] = (),
        escalation_receipts: tuple[str, ...] = (),
        injected_escalation_ids: tuple[int, ...] = (),
        approval_policy: ApprovalPolicy | None = None,
        query_preview: str = "",
        now: datetime | None = None,
    ) -> RunContext:
        return cls(
            uid=caller.uid,
            role=caller.role,
            delegation_token=caller.delegation_token,
            conversation_id=caller.conversation_id,
            trace_id=trace_id,
            actor_kind=actor_kind,
            page_context=page_context,
            chat_quota=chat_quota,
            admin_memories=admin_memories,
            user_memories=user_memories,
            site_directives=site_directives,
            escalation_receipts=escalation_receipts,
            injected_escalation_ids=injected_escalation_ids,
            approval_policy=approval_policy,
            query_preview=query_preview,
            now=now if now is not None else datetime.now(_SHANGHAI),
        )


def current_run_context() -> RunContext | None:
    """Return the active LangGraph `RunContext`, or `None` outside a graph run."""
    try:
        rt = get_runtime(RunContext)
    except Exception:  # noqa: BLE001
        return None
    ctx = getattr(rt, "context", None)
    return ctx if isinstance(ctx, RunContext) else None


def resolve_delegation_token(config: RunnableConfig | None = None) -> str:
    """Read caller delegation token from `RunContext` first, with fallback for direct tests."""
    ctx = current_run_context()
    if ctx is not None and ctx.delegation_token.strip():
        return ctx.delegation_token.strip()
    configurable = (config or {}).get("configurable") or {}
    token = configurable.get("delegation_token")
    return token.strip() if isinstance(token, str) and token.strip() else ""


def resolve_caller_uid(config: RunnableConfig | None = None) -> int:
    """Read caller uid from `RunContext` first, with fallback for direct tests."""
    ctx = current_run_context()
    if ctx is not None and ctx.uid > 0:
        return ctx.uid
    if not isinstance(config, dict):
        return 0
    configurable = config.get("configurable")
    if not isinstance(configurable, dict):
        return 0
    raw = configurable.get("uid")
    return int(raw) if isinstance(raw, int) and raw > 0 else 0
