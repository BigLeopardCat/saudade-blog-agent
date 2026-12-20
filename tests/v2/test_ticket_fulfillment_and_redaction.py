"""Tests for generic ticket fulfillment primitives, sensitive inbox masking, and redaction."""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import AsyncMock

from langchain_core.messages import ToolMessage

from agent.v2.client import ApiResult
from agent.v2.middleware import ToolCallIdMiddleware
from agent.v2.redaction import REDACTED, redact_secrets
from agent.v2.router import V2Runtime
from agent.v2.state import Role
from agent.v2.tools.admin import _format_support_cases, _run_admin_moderate_support
from agent.v2.tools.catalog import build_tool_registry
from agent.v2.tools.me import _format_inbox, _run_my_support
from agent.v2.tools.public import _format_faq_topics, format_extension_catalog
from mcp_servers.blog.ops_tools import _format_pending_block


def test_redact_secrets_scrubs_common_credentials_without_hurting_prose() -> None:
    sample = (
        "Run tool --authkey=secret_token_1234567890abcdef and "
        "Authorization: Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.payload.sig "
        "with sk-proj-abcdefghijklmnopqrstuvwxyz1234 and api_key=my_super_secret_value_999"
    )
    cleaned = redact_secrets(sample)
    assert "secret_token_1234567890abcdef" not in cleaned
    assert "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9" not in cleaned
    assert "sk-proj-abcdefghijklmnopqrstuvwxyz1234" not in cleaned
    assert "my_super_secret_value_999" not in cleaned
    assert cleaned.count(REDACTED) >= 4

    prose = "今天阅读了关于 Rust 异步状态机与 PostgreSQL 索引优化的文章 /article/42。"
    assert redact_secrets(prose) == prose


def test_middleware_redacts_tool_message_output() -> None:
    mw = ToolCallIdMiddleware()

    class _FakeReq:
        tool_call: dict[str, Any] = {"id": "call_redact_1", "name": "demo_tool"}

    async def _handler(_req: Any) -> ToolMessage:
        return ToolMessage(
            content="token leaked: --token=very_secret_credential_value_12345",
            tool_call_id="call_redact_1",
        )

    out = asyncio.run(mw.awrap_tool_call(_FakeReq(), _handler))  # type: ignore[arg-type]
    assert isinstance(out, ToolMessage)
    assert "very_secret_credential_value_12345" not in str(out.content)
    assert REDACTED in str(out.content)


def test_format_inbox_hides_sensitive_message_content_and_preserves_title() -> None:
    rendered = _format_inbox(
        {
            "unread_notifications": 0,
            "unread_messages": 2,
            "messages": [
                {
                    "id": 10,
                    "from_user_id": 1,
                    "title": "专属接入凭证已发放",
                    "content": "SHOULD_NEVER_BE_SHOWN",
                    "is_read": False,
                    "is_sensitive": True,
                },
                {
                    "id": 11,
                    "from_user_id": 2,
                    "title": "普通私信",
                    "content": "你好，请问文章里的配置怎么写？",
                    "is_read": True,
                    "is_sensitive": False,
                },
            ],
        }
    )
    assert "专属接入凭证已发放" in rendered
    assert "含机密内容，已隐藏正文" in rendered
    assert "SHOULD_NEVER_BE_SHOWN" not in rendered
    assert "**普通私信**：你好，请问文章里的配置怎么写？" in rendered


def test_my_support_open_forwards_optional_category() -> None:
    client = AsyncMock()
    client.post.return_value = ApiResult(
        ok=True,
        status=201,
        data={
            "id": 42,
            "kind": "ticket",
            "category": "custom_service",
            "subject": "申请扩展权限",
            "status": "waiting_staff",
        },
    )
    text, artifact = asyncio.run(
        _run_my_support(
            client,
            action="open",
            kind="ticket",
            category="Custom_Service",
            subject="申请扩展权限",
            body="用于测试环境联调",
        )
    )
    assert artifact == {}
    assert "category: custom_service" in text
    call_kwargs = client.post.call_args.kwargs
    assert call_kwargs["json_body"]["category"] == "custom_service"


def test_admin_moderate_support_allows_approve_and_reject() -> None:
    client = AsyncMock()
    client.post.return_value = ApiResult(ok=True, status=200, data={"id": 42, "status": "resolved"})

    approve_out = asyncio.run(
        _run_admin_moderate_support(
            client, action="approve", ids=[42], reply_text="同意开通", config=None
        )
    )
    assert "已批准通过" in approve_out
    assert "外部自动履约服务" in approve_out
    assert client.post.call_args.kwargs["json_body"] == {"action": "approve", "body": "同意开通"}

    reject_out = asyncio.run(
        _run_admin_moderate_support(
            client, action="reject", ids=[42], reply_text="信息不完整", config=None
        )
    )
    assert "已驳回" in reject_out
    assert client.post.call_args.kwargs["json_body"] == {"action": "reject", "body": "信息不完整"}


def test_faq_and_admin_support_list_render_category() -> None:
    faq_md = _format_faq_topics(
        [
            {
                "id": "ext-1",
                "category": "demo_category",
                "question": "如何申请扩展服务？",
                "answer": "直接提交工单即可。",
                "href": "/support",
            }
        ]
    )
    assert "[category: demo_category]" in faq_md

    list_md = _format_support_cases(
        [
            {
                "id": 9,
                "kind": "ticket",
                "category": "demo_category",
                "status": "waiting_staff",
                "ownerId": 3,
                "subject": "测试申请",
            }
        ]
    )
    assert "category: demo_category" in list_md


def test_dynamic_extension_catalog_injects_into_tool_descriptions_and_invalidates_cache() -> None:
    topics = [
        {"id": "builtin", "question": "内置问题？", "answer": "内置回答"},
        {
            "id": "ext-demo",
            "category": "Demo_Service",
            "question": "怎么申请演示服务权限？",
            "answer": "提交工单即可。",
        },
    ]
    catalog = format_extension_catalog(topics)
    assert catalog == "怎么申请演示服务权限（category=demo_service）"

    reg = build_tool_registry(role=Role.USER, extension_catalog=catalog)
    tools = {t.name: t for t in reg.tools_for_role(Role.USER)}
    assert "category=demo_service" in tools["browse_site"].description
    assert "category=demo_service" in tools["my_support"].description

    fake_client = AsyncMock()
    fake_client.get.return_value = ApiResult(ok=True, status=200, data=topics)
    rt = V2Runtime(client=fake_client)
    rt._compiled_graphs[Role.USER] = object()
    updated = asyncio.run(rt.refresh_support_extensions(force=True))
    assert updated == catalog
    assert Role.USER not in rt._compiled_graphs

    # Unchanged catalog keeps compiled graph cache intact for KV Prompt Cache stability.
    sentinel = object()
    rt._compiled_graphs[Role.USER] = sentinel
    asyncio.run(rt.refresh_support_extensions(force=True))
    assert rt._compiled_graphs[Role.USER] is sentinel


def test_mcp_ops_daily_brief_pending_block_shows_ticket_category() -> None:
    lines = _format_pending_block(
        comments=[],
        guestbook=[],
        quotas=[],
        tickets=[
            {"id": 77, "category": "demo_service", "subject": "申请演示服务"},
            {"id": 78, "subject": "常规咨询"},
        ],
    )
    rendered = "\n".join(lines)
    assert "待回复工单 #77 [category: demo_service]:" in rendered
    assert "待回复工单 #78:\n" in rendered
