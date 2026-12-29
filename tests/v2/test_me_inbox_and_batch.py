"""Unit tests for personal inbox pagination, detail lookup, and sensitive masking."""

from __future__ import annotations

import httpx
import pytest
from langchain_core.runnables import RunnableConfig

from agent.v2.client import BlogV1Client
from agent.v2.state import CallerIdentity, Role
from agent.v2.tools import build_tool_registry
from agent.v2.tools.me import _format_inbox_message_line, _format_inbox_notification_line


@pytest.mark.parametrize(
    "flag",
    [
        {"is_sensitive": True},
        {"sensitive": True},
        {"isSensitive": True},
        {"ai_readable": False},
    ],
)
def test_sensitive_aliases_mask_both_notifications_and_messages(flag: dict[str, object]) -> None:
    secret = "TOP_SECRET_CANARY_999"
    notif = {"id": 5, "title": "验证码", "content": secret, "is_read": False, **flag}
    msg = {
        "id": 8,
        "from_user_id": 1,
        "title": "私密信件",
        "content": secret,
        "is_read": False,
        **flag,
    }

    n_line = _format_inbox_notification_line(notif)
    m_line = _format_inbox_message_line(msg)
    assert secret not in n_line
    assert secret not in m_line
    assert "内容AI不可读" in n_line
    assert "内容AI不可读" in m_line


@pytest.mark.anyio
async def test_my_inbox_supports_pagination_and_detail_lookup() -> None:
    def _handler(req: httpx.Request) -> httpx.Response:
        path = req.url.path
        if path == "/api/v1/me/inbox":
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "data": {
                        "unread_notifications": 3,
                        "unread_messages": 1,
                        "notifications": [
                            {"id": 10, "title": "评论回复", "content": "你好", "is_read": False}
                        ],
                        "notifications_total": 12,
                        "notifications_has_more": True,
                        "messages": [
                            {
                                "id": 20,
                                "from_user_id": 1,
                                "title": "欢迎",
                                "content": "欢迎来到博客",
                                "is_read": False,
                            }
                        ],
                        "messages_total": 1,
                        "messages_has_more": False,
                    },
                },
            )
        if path == "/api/v1/me/notifications/10":
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "data": {
                        "id": 10,
                        "title": "评论回复",
                        "content": "这是完整通知正文内容。",
                        "is_read": False,
                    },
                },
            )
        if path == "/api/v1/me/messages/20":
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "data": {
                        "id": 20,
                        "from_user_id": 1,
                        "title": "私密通知",
                        "content": "SHOULD_NOT_SHOW",
                        "is_sensitive": True,
                    },
                },
            )
        return httpx.Response(404, json={"ok": False, "error": {"message": "not found"}})

    client = BlogV1Client(base_url="http://mock.local", transport=httpx.MockTransport(_handler))
    registry = build_tool_registry(role=Role.USER, client=client)
    my_inbox = next(t for t in registry.tools_for_role(Role.USER) if t.name == "my_inbox")
    caller = CallerIdentity(uid=7, role=Role.USER, delegation_token="tok", conversation_id=9101)
    cfg: RunnableConfig = {"configurable": {"thread_id": caller.thread_id}}

    overview = str(await my_inbox.ainvoke({"kind": "overview", "page": 1, "limit": 5}, config=cfg))
    assert "评论回复" in overview
    assert "page=2" in overview

    detail = str(await my_inbox.ainvoke({"kind": "notifications", "detail_id": 10}, config=cfg))
    assert "这是完整通知正文内容。" in detail

    sensitive_detail = str(
        await my_inbox.ainvoke({"kind": "messages", "detail_id": 20}, config=cfg)
    )
    assert "SHOULD_NOT_SHOW" not in sensitive_detail
