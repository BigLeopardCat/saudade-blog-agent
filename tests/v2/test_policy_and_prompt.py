"""Behavior tests for 3-tier risk classification and Prompt Cache prefix stability."""

from __future__ import annotations

from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from agent.stickers import STICKER_CATALOG, STICKER_NAMES
from agent.v2.extensions import SchedulerExtension
from agent.v2.middleware import build_stable_turn_message, inject_ephemeral_context
from agent.v2.policy import (
    FORBIDDEN_TIER1_ACTION_PREFIXES,
    FORBIDDEN_TIER1_ACTIONS,
    TOOL_BASE_TIER,
    build_proposal,
    classify_risk,
)
from agent.v2.prompt import build_system_prompt
from agent.v2.state import CallerIdentity, RiskTier, Role, RunContext
from agent.v2.tools import build_tool_registry


def test_three_tier_risk_classification() -> None:
    # Tier 0: reads & browser UI
    assert classify_risk("search_articles", {"query": "rust"}) is RiskTier.TIER_0_READ
    assert (
        classify_risk("page_action", {"action": "navigate", "target": "/about"})
        is RiskTier.TIER_0_READ
    )

    # Tier 1: routine reversible writes & business ops execute directly (no HITL friction)
    assert (
        classify_risk("my_action", {"action": "favorite", "ids": [42]})
        is RiskTier.TIER_1_LOW_WRITE
    )
    assert (
        classify_risk("my_action", {"action": "apply_quota", "reason": "继续学习"})
        is RiskTier.TIER_1_LOW_WRITE
    )
    assert (
        classify_risk("my_support", {"action": "prompt_feedback", "subject": "答疑"})
        is RiskTier.TIER_0_READ
    )
    assert (
        classify_risk("my_support", {"action": "resolve_and_rate", "rating": 5})
        is RiskTier.TIER_1_LOW_WRITE
    )
    assert (
        classify_risk("admin_manage_todo", {"action": "create", "text": "写博客"})
        is RiskTier.TIER_1_LOW_WRITE
    )
    assert (
        classify_risk("admin_manage_article", {"action": "publish", "article_ids": [42, 43]})
        is RiskTier.TIER_1_LOW_WRITE
    )
    assert (
        classify_risk(
            "admin_moderate", {"resource": "quota_request", "action": "approve", "ids": [3]}
        )
        is RiskTier.TIER_1_LOW_WRITE
    )
    assert (
        classify_risk("admin_manage_account", {"action": "reset_quota", "user_id": 9})
        is RiskTier.TIER_1_LOW_WRITE
    )

    # Tier 2 reserved strictly for dedicated destructive / broadcast / sanction /
    # paid-generation / hardware-command / unknown external tools (1 tool = 1 static risk tier).
    assert classify_risk("my_delete_notifications", {"ids": [1]}) is RiskTier.TIER_2_HIGH_WRITE
    assert (
        classify_risk("admin_delete_records", {"resource": "article", "ids": [42]})
        is RiskTier.TIER_2_HIGH_WRITE
    )
    assert (
        classify_risk("admin_publish_announcement", {"title": "维护", "content": "停机维护"})
        is RiskTier.TIER_2_HIGH_WRITE
    )
    assert (
        classify_risk("admin_sanction_account", {"action": "mute", "user_id": 9})
        is RiskTier.TIER_2_HIGH_WRITE
    )
    assert (
        classify_risk("admin_sanction_account", {"action": "freeze", "user_id": 9})
        is RiskTier.TIER_2_HIGH_WRITE
    )
    assert (
        classify_risk("admin_sanction_account", {"action": "set_role", "user_id": 9})
        is RiskTier.TIER_2_HIGH_WRITE
    )
    assert classify_risk("cancel_schedule", {"schedule_id": "sc_1"}) is RiskTier.TIER_2_HIGH_WRITE
    assert classify_risk("unknown_future_mcp_tool", {}) is RiskTier.TIER_2_HIGH_WRITE

    # Strict mode upgrades Tier 1 to Tier 2 while leaving Tier 0 direct
    assert (
        classify_risk("my_action", {"action": "favorite", "ids": [42]}, strict_mode=True)
        is RiskTier.TIER_2_HIGH_WRITE
    )
    assert classify_risk("search_articles", {}, strict_mode=True) is RiskTier.TIER_0_READ


def _collect_schema_enum_strings(node: Any) -> set[str]:
    found: set[str] = set()
    if isinstance(node, dict):
        if isinstance(node.get("enum"), list):
            for item in node["enum"]:
                if isinstance(item, str):
                    found.add(item.strip().lower())
        if isinstance(node.get("const"), str):
            found.add(node["const"].strip().lower())
        for val in node.values():
            found |= _collect_schema_enum_strings(val)
    elif isinstance(node, list):
        for item in node:
            found |= _collect_schema_enum_strings(item)
    return found


def test_static_risk_single_track_and_schema_contract_guard() -> None:
    """Fail-closed guard: no non-Tier-2 tool schema may expose destructive/sanction actions."""
    from agent.v2.client import BlogV1Client
    from agent.v2.steward.store import InMemoryStewardStore

    async def _noop_dispatch(
        action: str, name: str, cron: str, prompt: str, schedule_id: str
    ) -> str:
        return f"{action}:{name}:{cron}:{prompt}:{schedule_id}"

    sched_tools = SchedulerExtension(enabled=True, dispatcher=_noop_dispatch).build_tools(
        Role.ADMIN, BlogV1Client(base_url="http://blog.test")
    )
    reg = build_tool_registry(
        role=Role.ADMIN,
        extra_tools=sched_tools,
        steward_store=InMemoryStewardStore(),
    )
    admin_tools = reg.tools_for_role(Role.ADMIN)
    hitl = reg.interrupt_map(Role.ADMIN)

    for tool in admin_tools:
        # Every built-in / extension tool must be explicitly declared in TOOL_BASE_TIER
        assert tool.name in TOOL_BASE_TIER, f"Tool {tool.name!r} missing from TOOL_BASE_TIER"
        reg_risk = reg.risk_for(tool.name)
        policy_risk = classify_risk(tool.name)
        assert reg_risk is policy_risk, (
            f"Risk mismatch for {tool.name!r}: registry={reg_risk}, policy={policy_risk}"
        )
        # interrupt_map must match Tier 2 tools 1:1 with zero static/dynamic gap
        assert (tool.name in hitl) == (reg_risk is RiskTier.TIER_2_HIGH_WRITE)

        if reg_risk is RiskTier.TIER_2_HIGH_WRITE:
            continue
        args_schema = getattr(tool, "args_schema", None)
        if args_schema is None or not hasattr(args_schema, "model_json_schema"):
            continue
        enums = _collect_schema_enum_strings(args_schema.model_json_schema())
        forbidden_hits = {
            val
            for val in enums
            if val in FORBIDDEN_TIER1_ACTIONS
            or val.startswith(FORBIDDEN_TIER1_ACTION_PREFIXES)
        }
        assert not forbidden_hits, (
            f"Non-Tier-2 tool {tool.name!r} ({reg_risk.value}) exposes forbidden "
            f"destructive actions {sorted(forbidden_hits)} — split into a Tier 2 tool!"
        )


def test_system_prompt_is_concise_and_static_per_role() -> None:
    visitor_prompt = build_system_prompt(Role.VISITOR)
    admin_prompt = build_system_prompt(Role.ADMIN)
    zako_prompt = build_system_prompt(Role.ZAKO)

    assert len(visitor_prompt) < 700
    assert len(admin_prompt) < 700
    assert build_system_prompt(Role.ADMIN) == admin_prompt
    assert "主人" in admin_prompt
    assert "杂鱼" in zako_prompt
    assert "page_action" not in zako_prompt
    for prompt in (visitor_prompt, admin_prompt, zako_prompt):
        assert STICKER_CATALOG in prompt
        for name in STICKER_NAMES:
            assert f":{name}:" in prompt


def test_user_turn_context_and_proposal_formatting() -> None:
    caller = CallerIdentity.from_claims(uid=7, role="admin", conversation_id=99)
    assert caller.thread_id == "u7:c99"
    ts = datetime(2026, 12, 12, 19, 30, tzinfo=ZoneInfo("Asia/Shanghai"))
    ctx = RunContext.from_caller(
        caller,
        page_context={
            "url": "/support",
            "title": "客服中心",
            "page_excerpt": "常见问题：对话额度用完了怎么申请重置？\n登录后可以直接向泠月喵申请。",
        },
        now=ts,
    )
    msg = build_stable_turn_message("帮我解读这页内容", ctx)
    enriched = inject_ephemeral_context([msg], ctx)
    turn = str(enriched[0].content)
    assert "2026-12-12 19:30" in turn
    assert "/support" in turn
    assert "[当前页面内容摘录]" in turn
    assert "对话额度用完了怎么申请重置" in turn
    assert "帮我解读这页内容" in turn

    proposal = build_proposal(
        [
            {
                "id": "c1",
                "name": "admin_manage_article",
                "args": {"action": "publish", "article_ids": [62, 19, 54]},
            }
        ]
    )
    payload = proposal.to_dict()
    assert payload["kind"] == "hitl_approval"
    assert len(payload["items"]) == 1
    assert "admin_manage_article(" not in payload["title"]
    assert "公开发布文章" in payload["title"]
    item = payload["items"][0]
    assert "公开发布文章" in item["summary"]
    assert "#62、#19、#54" in item["summary"]
    assert all("admin_manage_article" not in f["label"] for f in item["fields"])
    assert any(f["label"] == "文章编号" and "#62、#19、#54" in f["value"] for f in item["fields"])
