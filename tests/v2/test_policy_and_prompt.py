"""Behavior tests for 3-tier risk classification and Prompt Cache prefix stability."""

from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

from agent.stickers import STICKER_CATALOG, STICKER_NAMES
from agent.v2.policy import build_proposal, classify_risk
from agent.v2.prompt import build_system_prompt, format_user_turn
from agent.v2.state import CallerIdentity, RiskTier, Role


def test_three_tier_risk_classification() -> None:
    # Tier 0: reads & browser UI
    assert classify_risk("search_articles", {"query": "rust"}) is RiskTier.TIER_0_READ
    assert (
        classify_risk("page_action", {"action": "navigate", "target": "/about"})
        is RiskTier.TIER_0_READ
    )

    # Tier 1: low-risk reversible writes
    assert (
        classify_risk("my_action", {"action": "favorite", "ids": [42]})
        is RiskTier.TIER_1_LOW_WRITE
    )
    assert (
        classify_risk("admin_manage_todo", {"action": "create", "text": "写博客"})
        is RiskTier.TIER_1_LOW_WRITE
    )
    assert (
        classify_risk("admin_manage_article", {"action": "pin", "article_ids": [42]})
        is RiskTier.TIER_1_LOW_WRITE
    )

    # Dynamic escalation to Tier 2 on destructive actions or batch > 1
    assert (
        classify_risk("my_action", {"action": "delete_notification", "ids": [1]})
        is RiskTier.TIER_2_HIGH_WRITE
    )
    assert (
        classify_risk("admin_manage_article", {"action": "publish", "article_ids": [42]})
        is RiskTier.TIER_2_HIGH_WRITE
    )
    assert (
        classify_risk("admin_manage_article", {"action": "pin", "article_ids": [42, 43]})
        is RiskTier.TIER_2_HIGH_WRITE
    )

    # Always Tier 2 & unknown tools fail closed
    assert (
        classify_risk("admin_manage_account", {"action": "mute", "user_id": 9})
        is RiskTier.TIER_2_HIGH_WRITE
    )
    assert classify_risk("unknown_future_mcp_tool", {}) is RiskTier.TIER_2_HIGH_WRITE

    # Strict mode upgrades Tier 1 to Tier 2 while leaving Tier 0 direct
    assert (
        classify_risk("my_action", {"action": "favorite", "ids": [42]}, strict_mode=True)
        is RiskTier.TIER_2_HIGH_WRITE
    )
    assert classify_risk("search_articles", {}, strict_mode=True) is RiskTier.TIER_0_READ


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
    turn = format_user_turn("帮我查文章", caller, page_context={"url": "/article/42"}, now=ts)
    assert "2026-12-12 19:30" in turn
    assert "/article/42" in turn
    assert turn.endswith("帮我查文章")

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
