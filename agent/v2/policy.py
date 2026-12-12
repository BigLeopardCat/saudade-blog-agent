"""Three-tier risk classification and HITL proposal formatting (ADR-0040).

Routing inspects both static tool risk declarations and runtime arguments so that:
- Tier 0 (read / transient UI) executes immediately and in parallel.
- Tier 1 (low-risk reversible writes) executes immediately with clear receipt.
- Tier 2 (destructive, batch > 1, public broadcast, account/role, quota/scheduled)
  pauses via native LangGraph `interrupt()` for explicit user approval.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from agent.v2.state import RiskTier

# Static baseline tier for every built-in v2 tool.
# Unknown tools fail closed to TIER_2_HIGH_WRITE so newly added write tools
# (including external MCP tools) cannot silently mutate state without policy review.
TOOL_BASE_TIER: dict[str, RiskTier] = {
    # Tier 0: read-only & transient browser UI actions
    "search_articles": RiskTier.TIER_0_READ,
    "read_article": RiskTier.TIER_0_READ,
    "browse_site": RiskTier.TIER_0_READ,
    "page_action": RiskTier.TIER_0_READ,
    "my_inbox": RiskTier.TIER_0_READ,
    "my_activity": RiskTier.TIER_0_READ,
    "admin_overview": RiskTier.TIER_0_READ,
    "admin_list": RiskTier.TIER_0_READ,
    # Tier 1 default (may dynamically escalate to Tier 2 based on args)
    "my_action": RiskTier.TIER_1_LOW_WRITE,
    "admin_manage_article": RiskTier.TIER_1_LOW_WRITE,
    "admin_manage_taxonomy": RiskTier.TIER_1_LOW_WRITE,
    "admin_manage_todo": RiskTier.TIER_1_LOW_WRITE,
    # Tier 2 always: moderation/broadcast/account/scheduling/image-gen
    "admin_moderate": RiskTier.TIER_2_HIGH_WRITE,
    "admin_manage_announcement": RiskTier.TIER_2_HIGH_WRITE,
    "admin_manage_account": RiskTier.TIER_2_HIGH_WRITE,
    "manage_schedule": RiskTier.TIER_2_HIGH_WRITE,
    "generate_image": RiskTier.TIER_2_HIGH_WRITE,
}

_DESTRUCTIVE_ACTIONS = frozenset({
    "delete",
    "delete_notification",
    "publish",
    "unpublish",
    "freeze",
    "unfreeze",
    "mute",
    "unmute",
    "set_role",
    "notify",
})

_BATCH_LIST_KEYS = ("ids", "article_ids", "target_ids")


def classify_risk(
    tool_name: str,
    args: Mapping[str, Any] | None = None,
    *,
    strict_mode: bool = False,
) -> RiskTier:
    """Classify a concrete tool call into Tier 0, Tier 1, or Tier 2."""
    base = TOOL_BASE_TIER.get(tool_name, RiskTier.TIER_2_HIGH_WRITE)
    if base is RiskTier.TIER_0_READ:
        return RiskTier.TIER_0_READ
    if strict_mode or base is RiskTier.TIER_2_HIGH_WRITE:
        return RiskTier.TIER_2_HIGH_WRITE

    params = args or {}
    action = str(params.get("action") or "").strip().lower()
    if action in _DESTRUCTIVE_ACTIONS:
        return RiskTier.TIER_2_HIGH_WRITE

    for key in _BATCH_LIST_KEYS:
        value = params.get(key)
        if isinstance(value, Sequence) and not isinstance(value, str | bytes) and len(value) > 1:
            return RiskTier.TIER_2_HIGH_WRITE

    return RiskTier.TIER_1_LOW_WRITE


@dataclass(frozen=True)
class ApprovalItem:
    call_id: str
    tool: str
    args: dict[str, Any]
    summary: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "call_id": self.call_id,
            "tool": self.tool,
            "args": self.args,
            "summary": self.summary,
        }


@dataclass(frozen=True)
class ApprovalProposal:
    """Payload passed to LangGraph `interrupt()` and forwarded to frontend confirmation card."""

    title: str
    items: tuple[ApprovalItem, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": "hitl_approval",
            "title": self.title,
            "items": [item.to_dict() for item in self.items],
        }


def _describe_call(tool_name: str, args: Mapping[str, Any]) -> str:
    action = str(args.get("action") or "").strip()
    targets: list[str] = []
    for key in ("article_ids", "ids", "user_id", "article_id", "id", "title", "name"):
        val = args.get(key)
        if val is not None and val != "" and val != []:
            targets.append(f"{key}={val}")
    detail = ", ".join(targets[:4])
    if action and detail:
        return f"{tool_name}({action}: {detail})"
    if action:
        return f"{tool_name}({action})"
    return f"{tool_name}({detail})" if detail else tool_name


def build_proposal(tool_calls: Sequence[Mapping[str, Any]]) -> ApprovalProposal:
    """Create a concise, user-readable confirmation card payload for Tier 2 calls."""
    items = tuple(
        ApprovalItem(
            call_id=str(call.get("id") or ""),
            tool=str(call.get("name") or ""),
            args=dict(call.get("args") or {}),
            summary=_describe_call(str(call.get("name") or ""), call.get("args") or {}),
        )
        for call in tool_calls
    )
    title = (
        f"请确认执行 {len(items)} 项高影响操作"
        if len(items) > 1
        else f"请确认执行操作：{items[0].summary}" if items else "请确认执行操作"
    )
    return ApprovalProposal(title=title, items=items)
