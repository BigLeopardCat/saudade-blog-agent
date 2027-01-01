"""Typed models for the ADR-0041 Agent-side Run runtime and Agent Protocol subset."""

from __future__ import annotations

from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, Field, model_validator


def utc_now_iso() -> str:
    """Return current UTC timestamp in ISO-8601 format."""
    return datetime.now(UTC).isoformat(timespec="milliseconds")


class RunStatus(StrEnum):
    """Lifecycle states for a single Agent run."""

    QUEUED = "queued"
    RUNNING = "running"
    INTERRUPTED = "interrupted"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"

    @property
    def is_active(self) -> bool:
        return self in {RunStatus.QUEUED, RunStatus.RUNNING}

    @property
    def is_terminal(self) -> bool:
        return not self.is_active


class ActorKind(StrEnum):
    """Who initiated a run (interactive user or ADR-0042 autonomous steward)."""

    USER = "user"
    STEWARD = "steward"


class RunTrigger(StrEnum):
    """What triggered a run."""

    CHAT = "chat"
    RESUME = "resume"
    EVENT = "event"
    SCHEDULE = "schedule"
    HEARTBEAT = "heartbeat"


class MultitaskStrategy(StrEnum):
    """How to handle a new run while another run is active on the same thread."""

    REJECT = "reject"
    INTERRUPT = "interrupt"


class MessagePart(BaseModel):
    """Structured content part stored in `thread_message` display projections."""

    type: Literal["text", "approval_card", "receipt", "client_action"]
    text: str | None = None
    data: dict[str, Any] | None = None


class ThreadMessage(BaseModel):
    """Single source-of-truth display message aligned by `message_id` with LangGraph."""

    message_id: str
    thread_id: str
    run_id: str | None = None
    client_turn_id: str | None = None
    role: Literal["user", "assistant", "system"]
    parts: list[MessagePart] = Field(default_factory=list)
    created_at: str = Field(default_factory=utc_now_iso)


class RunRecord(BaseModel):
    """Persistent execution record for a decoupled Agent run."""

    run_id: str
    thread_id: str
    owner_uid: int
    actor_kind: ActorKind = ActorKind.USER
    trigger: RunTrigger = RunTrigger.CHAT
    status: RunStatus = RunStatus.QUEUED
    client_turn_id: str | None = None
    parent_run_id: str | None = None
    proposal_id: str | None = None
    proposal_resolved: bool = False
    error_code: str | None = None
    error_message: str | None = None
    usage: dict[str, Any] = Field(default_factory=dict)
    created_at: str = Field(default_factory=utc_now_iso)
    started_at: str | None = None
    finished_at: str | None = None


class RunEventRecord(BaseModel):
    """Monotonically sequenced event persisted in `agent_run_event` for resumable SSE."""

    run_id: str
    seq: int
    event_type: str
    payload: dict[str, Any] = Field(default_factory=dict)
    created_at: str = Field(default_factory=utc_now_iso)


class CreateRunRequest(BaseModel):
    """Body for `POST /v1/threads/{thread_id}/runs`."""

    message: str = Field(default="", max_length=16000)
    page_context: dict[str, Any] | None = None
    chat_quota: dict[str, Any] | None = None
    images: list[str] | None = None
    client_turn_id: str | None = Field(default=None, max_length=64)
    multitask_strategy: MultitaskStrategy = MultitaskStrategy.REJECT
    approval_policy: dict[str, Any] | None = None

    @model_validator(mode="after")
    def _require_text_or_images(self) -> CreateRunRequest:
        if not self.message.strip() and not self.images:
            raise ValueError("消息内容和图片不能同时为空")
        return self


class ResumeRunRequest(BaseModel):
    """Body for `POST /v1/runs/{run_id}/resume`."""

    proposal_id: str = Field(..., min_length=1, max_length=64)
    decision: Literal["approve", "edit", "reject"]
    feedback: str | None = Field(default=None, max_length=2000)
    edited_action: dict[str, Any] | None = None


class RewindThreadRequest(BaseModel):
    """Body for `POST /v1/threads/{thread_id}/rewind`."""

    before_message_id: str | None = Field(default=None, min_length=1, max_length=64)
    client_turn_id: str | None = Field(default=None, min_length=1, max_length=64)

    @model_validator(mode="after")
    def _require_target(self) -> RewindThreadRequest:
        if not self.before_message_id and not self.client_turn_id:
            raise ValueError("before_message_id 或 client_turn_id 至少需要提供一个")
        return self


class ThreadMessagesResponse(BaseModel):
    """Paginated response for `GET /v1/threads/{thread_id}/messages`."""

    thread_id: str
    messages: list[ThreadMessage]
    has_more: bool = False


class RunStoreError(RuntimeError):
    """Base error raised by `RunStore` / `RunManager`."""


class ActiveRunConflictError(RunStoreError):
    """Raised when a thread already has a queued or running run."""

    def __init__(self, thread_id: str, active_run_id: str = "") -> None:
        self.thread_id = thread_id
        self.active_run_id = active_run_id
        super().__init__(f"Thread {thread_id} already has an active run")


class RunNotFoundError(RunStoreError):
    """Raised when a referenced `run_id` does not exist."""


class StaleProposalError(RunStoreError):
    """Raised when HITL resume targets an expired, resolved, or mismatched proposal."""


class InvalidEditActionError(RunStoreError):
    """Raised when an HITL `edit` payload tries to swap tools or tamper with locked targets."""
