"""Tests for generic ticket fulfillment primitives, sensitive inbox masking, and redaction."""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import AsyncMock

from langchain_core.messages import ToolMessage

from agent.v2.client import ApiResult
from agent.v2.middleware import ToolCallIdMiddleware
from agent.v2.observability import build_otlp_payload
from agent.v2.redaction import profile_for_tool, redact_secrets, redact_with_report
from agent.v2.router import V2Runtime
from agent.v2.state import Role
from agent.v2.tools.admin import _format_support_cases, _run_admin_moderate_support
from agent.v2.tools.catalog import build_tool_registry
from agent.v2.tools.me import _format_inbox, _run_my_support
from agent.v2.tools.public import _format_faq_topics, format_extension_catalog
from agent.v2.trace import TurnTrace
from mcp_servers.blog.ops_tools import _format_pending_block


def test_redact_secrets_scrubs_common_credentials_without_hurting_prose() -> None:
    jwt_val = (
        "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9."
        "eyJzdWIiOiIxMjM0NTY3ODkwIn0."
        "SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c"
    )
    sample = (
        "Run tool --authkey=secret_token_1234567890abcdef "
        "postgres://saudade:SuperSecretPass99@127.0.0.1:5432/blog "
        f"Authorization: Bearer {jwt_val} and bare {jwt_val} "
        "with sk-proj-abcdefghijklmnopqrstuvwxyz1234 and api_key=my_super_secret_value_999"
    )
    rep = redact_with_report(sample, profile="secrets")
    assert "secret_token_1234567890abcdef" not in rep.text
    assert "SuperSecretPass99" not in rep.text
    assert "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9" not in rep.text
    assert "sk-proj-abcdefghijklmnopqrstuvwxyz1234" not in rep.text
    assert "my_super_secret_value_999" not in rep.text
    assert "[REDACTED:dsn]" in rep.text
    assert "[REDACTED:auth_flag]" in rep.text
    assert "[REDACTED:bearer]" in rep.text
    assert "[REDACTED:jwt]" in rep.text
    assert "[REDACTED:provider_key]" in rep.text
    assert "[REDACTED:kv_secret]" in rep.text
    assert rep.count >= 6

    # Tech-blog code examples & prose stay intact under `secrets` profile.
    prose = (
        "今天阅读了关于 Rust 异步状态机与 PostgreSQL 索引优化的文章 /article/42，"
        "本地示例 IP 192.168.1.1，commit 7c01b585。"
    )
    assert redact_secrets(prose, profile="secrets") == prose


def test_strict_redaction_validates_checksums_and_catches_bare_hex_keys() -> None:
    bare_hex = "a1b2c3d4e5f60718293a4b5c6d7e8f90a1b2c3d4e5f60718"
    sample = (
        f"凭证：\n{bare_hex}\n"
        "手机 13800138000，身份证 11010519491231002X，假身份证 110105194912310029，"
        "测试卡 4111111111111111，普通长编号 4111111111111112"
    )
    rep = redact_with_report(sample, profile="strict")
    assert bare_hex not in rep.text
    assert "13800138000" not in rep.text
    assert "11010519491231002X" not in rep.text
    assert "4111111111111111" not in rep.text
    # Invalid checksums are NOT falsely redacted.
    assert "110105194912310029" in rep.text
    assert "4111111111111112" in rep.text
    assert {"hex_secret", "cn_phone", "cn_id_card", "bank_card"} <= set(rep.rules)
    assert profile_for_tool("my_inbox") == "strict"
    assert profile_for_tool("read_article") == "secrets"


def test_middleware_and_trace_record_redaction_observability() -> None:
    mw = ToolCallIdMiddleware()

    class _FakeReq:
        tool_call: dict[str, Any] = {"id": "call_redact_1", "name": "my_support"}

    async def _handler(_req: Any) -> ToolMessage:
        return ToolMessage(
            content="token leaked: --token=very_secret_credential_value_12345 电话 13912345678",
            name="my_support",
            tool_call_id="call_redact_1",
        )

    out = asyncio.run(mw.awrap_tool_call(_FakeReq(), _handler))  # type: ignore[arg-type]
    assert isinstance(out, ToolMessage)
    assert "very_secret_credential_value_12345" not in str(out.content)
    assert "13912345678" not in str(out.content)
    assert "[REDACTED:auth_flag]" in str(out.content)
    assert "[REDACTED:cn_phone]" in str(out.content)
    assert out.additional_kwargs["redaction"]["count"] == 2

    trace = TurnTrace(
        thread_id="t1",
        uid=2,
        role="user",
        conversation_id=9,
        kind="stream",
        message_preview="帮我查下 postgres://u:MyPass1234@db/app 连不上",
        model="deepseek-chat",
        error="upstream failed with Bearer secret_bearer_token_abcdefghij",
    )
    trace.record_update({"tools": {"messages": [out]}})
    rec = trace.to_record()
    assert "MyPass1234" not in rec["message_preview"]
    assert "secret_bearer_token_abcdefghij" not in str(rec["error"])
    assert rec["redaction_count"] == 4
    assert {"auth_flag", "bearer", "cn_phone", "dsn"} <= set(rec["redaction_rules"])

    otlp = build_otlp_payload(rec)
    attrs = {
        a["key"]: a["value"]
        for a in otlp["resourceSpans"][0]["scopeSpans"][0]["spans"][0]["attributes"]
    }
    assert attrs["saudade.redaction.count"] == {"intValue": "4"}
    assert "auth_flag" in attrs["saudade.redaction.rules"]["stringValue"]


def test_format_inbox_hides_sensitive_message_content_and_preserves_title() -> None:
    rendered = _format_inbox(
        {
            "unread_notifications": 1,
            "unread_messages": 2,
            "notifications": [
                {
                    "id": 21,
                    "title": "专属接入凭证已发放",
                    "content": "SHOULD_NEVER_BE_SHOWN_NOTICE",
                    "is_read": False,
                    "is_sensitive": True,
                }
            ],
            "messages": [
                {
                    "id": 10,
                    "from_user_id": 1,
                    "title": "私密站内信",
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
    assert "[私密] **专属接入凭证已发放（内容AI不可读）**" in rendered
    assert "SHOULD_NEVER_BE_SHOWN_NOTICE" not in rendered
    assert "[私密] 来自用户 #1 **私密站内信（内容AI不可读）**" in rendered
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


def test_streaming_usage_deduplication_prevents_chunk_multiplication() -> None:
    from collections.abc import AsyncIterator

    from langchain_core.language_models.chat_models import BaseChatModel
    from langchain_core.messages import AIMessageChunk
    from langchain_core.outputs import ChatGenerationChunk

    from models.cancellable import CancellableModel

    class _BaseDuplicateUsageModel(BaseChatModel):
        def _generate(self, *args: Any, **kwargs: Any) -> Any:
            raise NotImplementedError

        async def _astream(self, *args: Any, **kwargs: Any) -> AsyncIterator[ChatGenerationChunk]:
            usage = {
                "input_tokens": 8744,
                "output_tokens": 90,
                "total_tokens": 8834,
                "input_token_details": {"cache_read": 7930},
            }
            billing = {"provider_billing_source": "go", "provider_list_cost_usd": 0.00026}
            for piece in ("主人", "好呀", "～"):
                yield ChatGenerationChunk(
                    message=AIMessageChunk(
                        content=piece,
                        usage_metadata=dict(usage),
                        response_metadata={"provider_billing": dict(billing)},
                    ),
                    generation_info={"provider_billing": dict(billing)},
                )

    class _TestModel(CancellableModel, _BaseDuplicateUsageModel):
        @property
        def _llm_type(self) -> str:
            return "test-dup-usage"

    async def _collect() -> AIMessageChunk | None:
        model = _TestModel()
        merged: AIMessageChunk | None = None
        async for gen in model._astream([]):
            msg = gen.message
            assert isinstance(msg, AIMessageChunk)
            merged = msg if merged is None else merged + msg
        return merged

    final_msg = asyncio.run(_collect())
    assert final_msg is not None
    assert final_msg.content == "主人好呀～"
    assert final_msg.usage_metadata is not None
    assert final_msg.usage_metadata["input_tokens"] == 8744
    assert final_msg.usage_metadata["input_token_details"]["cache_read"] == 7930
    assert final_msg.response_metadata["provider_billing"]["provider_billing_source"] == "go"


def test_page_action_supports_profile_and_blocks_fake_article_ids() -> None:
    from agent.v2.tools.public import _run_page_action

    fake_client = AsyncMock()
    fake_client.get.side_effect = lambda path, **kw: (
        ApiResult(ok=True, status=200, data={"id": 128, "title": "执行链解析"})
        if path.endswith("/128")
        else ApiResult(ok=False, status=404, error_message="文章不存在")
    )

    msg_profile, art_profile = asyncio.run(
        _run_page_action(fake_client, action="navigate", target="站内信箱")
    )
    assert art_profile == {"client_action": {"action": "navigate", "path": "/profile?tab=mailbox"}}
    assert "/profile?tab=mailbox" in msg_profile

    _, art_home_profile = asyncio.run(
        _run_page_action(fake_client, action="navigate", target="个人中心")
    )
    assert art_home_profile == {"client_action": {"action": "navigate", "path": "/profile"}}

    msg_zero, art_zero = asyncio.run(
        _run_page_action(fake_client, action="navigate", target="/article/017000")
    )
    assert art_zero == {}
    assert "不支持" in msg_zero

    msg_404, art_404 = asyncio.run(
        _run_page_action(fake_client, action="navigate", target="/article/99999")
    )
    assert art_404 == {}
    assert "不存在" in msg_404 and "search_articles" in msg_404

    msg_ok, art_ok = asyncio.run(
        _run_page_action(fake_client, action="navigate", target="/article/128")
    )
    assert art_ok == {"client_action": {"action": "navigate", "path": "/article/128"}}
    assert "《执行链解析》" in msg_ok
