"""Strongly typed models and untrusted-content isolation for ADR-0042 Autonomous Steward."""

from __future__ import annotations

import re
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from pydantic import BaseModel, Field

TriggerType = Literal["event", "heartbeat", "schedule", "watchlist", "manual"]
StewardCategory = Literal["moderation", "support", "quota", "content", "ops", "digest"]
StewardLevel = Literal["L0", "L1", "L2", "L3"]
MemoryKind = Literal["preference", "rule", "watchlist", "site_fact", "directive"]
MemorySource = Literal["explicit_admin", "inferred_from_approval", "steward_auto"]
ProposalPriority = Literal["P0", "P1", "P2"]
ProposalStatus = Literal["pending", "approved", "edited", "dismissed", "expired"]


def utc_now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def utc_after_hours_iso(hours: float) -> str:
    return (datetime.now(UTC) + timedelta(hours=hours)).isoformat(timespec="seconds")


_CLOSING_UNTRUSTED_RE = re.compile(r"</\s*untrusted_visitor_content\s*>", re.IGNORECASE)


def wrap_untrusted_content(text: str, *, source: str, max_chars: int = 800) -> str:
    """Wrap visitor-authored text with explicit boundary tags to mitigate Prompt Injection.

    Strips control characters and neutralizes closing boundary tags inside the payload.
    """
    cleaned = "".join(
        ch for ch in str(text or "") if ch in "\n\t" or (ord(ch) >= 32 and ord(ch) != 127)
    )
    safe_src = "".join(
        ch for ch in str(source or "unknown") if ch.isalnum() or ch in "#:_.-/"
    )[:64]
    neutralized = _CLOSING_UNTRUSTED_RE.sub("[/untrusted_visitor_content]", cleaned)
    clipped = neutralized.strip()[:max_chars]
    return (
        f'<untrusted_visitor_content source="{safe_src}">\n'
        f"{clipped}\n"
        "</untrusted_visitor_content>"
    )


class LedgerEntry(BaseModel):
    """One auditable record of what the Steward observed, did, or proposed."""

    id: int = 0
    owner_uid: int
    run_id: str = Field(default_factory=lambda: f"st_{uuid.uuid4().hex[:16]}")
    occurred_at: str = Field(default_factory=utc_now_iso)
    trigger_type: TriggerType = "heartbeat"
    category: StewardCategory = "ops"
    autonomy_level: StewardLevel = "L0"
    summary: str
    target_ref: str = ""
    action_taken: str = ""
    undo_payload: dict[str, Any] | None = None
    reported_at: str | None = None


class MemoryItem(BaseModel):
    """Explicit, editable administrator preference, rule, watchlist item, or site fact."""

    id: int = 0
    owner_uid: int
    kind: MemoryKind
    key: str = Field(min_length=1, max_length=120)
    content: str = Field(min_length=1, max_length=1000)
    meta: dict[str, Any] = Field(default_factory=dict)
    confidence: float = 1.0
    source: MemorySource = "explicit_admin"
    active: bool = True
    expires_at: str | None = None
    updated_at: str = Field(default_factory=utc_now_iso)


class StewardProposal(BaseModel):
    """Structured L3 proposal awaiting explicit administrator decision."""

    id: str = Field(default_factory=lambda: f"sp_{uuid.uuid4().hex[:12]}")
    owner_uid: int
    run_id: str = Field(default_factory=lambda: f"st_{uuid.uuid4().hex[:16]}")
    priority: ProposalPriority = "P1"
    category: StewardCategory = "ops"
    title: str = Field(min_length=1, max_length=160)
    rationale: str = Field(min_length=1, max_length=1500)
    recommended_op: dict[str, Any] = Field(default_factory=dict)
    alternatives: list[dict[str, Any]] = Field(default_factory=list)
    status: ProposalStatus = "pending"
    admin_feedback: str = ""
    expires_at: str = Field(default_factory=lambda: utc_after_hours_iso(72))
    created_at: str = Field(default_factory=utc_now_iso)
    resolved_at: str | None = None


class StewardSignal(BaseModel):
    """Deterministic 0-token signal emitted by event or heartbeat perception."""

    signature: str
    priority: ProposalPriority
    category: StewardCategory
    title: str
    detail: str
    target_ref: str = ""
    recommended_op: dict[str, Any] = Field(default_factory=dict)
    is_recovery: bool = False


class TickReport(BaseModel):
    """Compact summary returned by a single deterministic Steward perception tick."""

    run_id: str
    owner_uid: int
    events_consumed: int = 0
    signals_detected: int = 0
    proposals_created: int = 0
    notifications_sent: int = 0
    watchlist_triggered: int = 0
    skipped_quiet_hours: bool = False
    summary: str = ""
