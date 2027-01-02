"""Tests for batch gallery/inbox tools, anti-loop read guardrails, and Langfuse v4 telemetry."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.runnables import RunnableConfig

from agent.v2.client import BlogV1Client
from agent.v2.middleware import ToolCallIdMiddleware, turn_tool_dedup_scope
from agent.v2.observability import build_otlp_payload
from agent.v2.tools.admin_gallery import build_admin_gallery_tools
from agent.v2.tools.me import build_me_tools
from agent.v2.tools.public import build_public_tools
from agent.v2.trace import TurnTrace
from scripts.eval.online_langfuse_scorer import score_trace_deterministic


def _span_attrs(span: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for item in span.get("attributes") or []:
        key = item["key"]
        val = item["value"]
        if "stringValue" in val:
            out[key] = val["stringValue"]
        elif "intValue" in val:
            out[key] = int(val["intValue"])
        elif "doubleValue" in val:
            out[key] = float(val["doubleValue"])
        elif "boolValue" in val:
            out[key] = bool(val["boolValue"])
        elif "arrayValue" in val:
            out[key] = [v.get("stringValue") for v in val["arrayValue"].get("values", [])]
    return out


@pytest.mark.anyio
async def test_gallery_batch_move_and_merge_folder_single_call() -> None:
    seen_bodies: list[dict[str, Any]] = []

    def _handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        seen_bodies.append(body)
        if body["action"] == "batch_move":
            return httpx.Response(
                200,
                json={"ok": True, "data": {"changed_ids": [1, 2, 3], "affected": 3}},
            )
        if body["action"] == "merge_folder":
            return httpx.Response(
                200,
                json={"ok": True, "data": {"changed_ids": [4, 5], "affected": 3}},
            )
        return httpx.Response(400)

    client = BlogV1Client(
        base_url="http://mock.local", transport=httpx.MockTransport(_handler)
    )
    tool = build_admin_gallery_tools(client)[0]
    cfg: RunnableConfig = {"configurable": {"uid": 1}}
    try:
        out_batch = await tool.ainvoke(
            {
                "action": "batch_move",
                "moves": [
                    {"folder_id": 10, "image_ids": [1, 2]},
                    {"folder_id": 11, "image_ids": [3]},
                ],
            },
            config=cfg,
        )
        assert "原子更新 3 张图片" in str(out_batch)
        assert seen_bodies[0]["action"] == "batch_move"
        assert len(seen_bodies[0]["moves"]) == 2

        out_merge = await tool.ainvoke(
            {"action": "merge_folder", "source_folder_id": 12, "folder_id": 10},
            config=cfg,
        )
        assert "目录 #12" in str(out_merge) and "目录 #10" in str(out_merge)
        assert seen_bodies[1]["source_folder_id"] == 12
    finally:
        await client.aclose()


@pytest.mark.anyio
async def test_inbox_surfaces_deletable_ids_and_read_article_supports_multi_section() -> None:
    long_md = (
        "# 架构\n" + ("背景" * 2600) + "\n\n## 第一节\n核心实现A。\n\n## 第二节\n核心实现B。\n"
    )

    def _handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/api/v1/me/inbox":
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "data": {
                        "unread_notifications": 2,
                        "unread_messages": 1,
                        "page": 1,
                        "limit": 25,
                        "notifications_total": 2,
                        "notifications_has_more": False,
                        "notifications": [
                            {"id": 101, "title": "系统通知", "content": "a", "is_important": False},
                            {"id": 102, "title": "重要公告", "content": "b", "is_important": True},
                        ],
                        "messages_total": 1,
                        "messages_has_more": False,
                        "messages": [
                            {
                                "id": 201,
                                "from_user_id": 2,
                                "title": "问候",
                                "content": "hi",
                                "is_important": False,
                            }
                        ],
                    },
                },
            )
        if req.url.path == "/api/v1/public/articles/42":
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "data": {
                        "id": 42,
                        "title": "长文测试",
                        "content": long_md,
                        "headings": [
                            {"level": 1, "title": "架构"},
                            {"level": 2, "title": "第一节"},
                            {"level": 2, "title": "第二节"},
                        ],
                    },
                },
            )
        return httpx.Response(404)

    client = BlogV1Client(
        base_url="http://mock.local", transport=httpx.MockTransport(_handler)
    )
    me_tools = {t.name: t for t in build_me_tools(client)}
    pub_tools = {t.name: t for t in build_public_tools(client)}
    cfg: RunnableConfig = {"configurable": {"uid": 1}}
    try:
        inbox_out = str(await me_tools["my_inbox"].ainvoke({"kind": "overview"}, config=cfg))
        assert "本页可批量清理非重要通知ID（共 1 条" in inbox_out
        assert "[101]" in inbox_out
        assert "[201]" in inbox_out

        art_out = str(
            await pub_tools["read_article"].ainvoke(
                {"article_id": 42, "section_title": "第一节，第二节"},
                config=cfg,
            )
        )
        assert "核心实现A" in art_out and "核心实现B" in art_out
    finally:
        await client.aclose()


@pytest.mark.anyio
async def test_read_tool_bucket_loop_guard_caps_excess_searches_and_inbox_polls() -> None:
    mw = ToolCallIdMiddleware(tool_budget=10)
    executed: list[str] = []

    async def _handler(req: Any) -> ToolMessage:
        executed.append(str(req.tool_call["id"]))
        return ToolMessage(
            content="ok", name=req.tool_call["name"], tool_call_id=req.tool_call["id"]
        )

    class _Req:
        def __init__(self, cid: str, name: str, args: dict[str, Any]) -> None:
            self.tool_call = {"id": cid, "name": name, "args": args}

    with turn_tool_dedup_scope():
        r1 = await mw.awrap_tool_call(_Req("c1", "search_articles", {"query": "Rust"}), _handler)
        r2 = await mw.awrap_tool_call(_Req("c2", "search_articles", {"query": "Tokio"}), _handler)
        r3 = await mw.awrap_tool_call(_Req("c3", "search_articles", {"query": "Async"}), _handler)
        assert executed == ["c1", "c2"]
        assert isinstance(r1, ToolMessage) and r1.content == "ok"
        assert isinstance(r2, ToolMessage) and r2.content == "ok"
        assert isinstance(r3, ToolMessage) and "已执行 2 次文章检索" in str(r3.content)

        # my_inbox listing capped at 2, while detail_id reads are NOT blocked by list cap.
        await mw.awrap_tool_call(_Req("i1", "my_inbox", {"kind": "overview"}), _handler)
        await mw.awrap_tool_call(
            _Req("i2", "my_inbox", {"kind": "notifications", "page": 2}), _handler
        )
        i3 = await mw.awrap_tool_call(
            _Req("i3", "my_inbox", {"kind": "messages", "page": 1}), _handler
        )
        i4 = await mw.awrap_tool_call(
            _Req("i4", "my_inbox", {"kind": "notifications", "detail_id": 88}), _handler
        )
        assert isinstance(i3, ToolMessage) and "已多次拉取收件箱" in str(i3.content)
        assert isinstance(i4, ToolMessage) and i4.content == "ok"

    # read_article same-article cap (<= 2) when char_offset <= 0; char_offset > 0 allowed.
    with turn_tool_dedup_scope():
        a1 = await mw.awrap_tool_call(
            _Req("a1", "read_article", {"article_id": 101}), _handler
        )
        a2 = await mw.awrap_tool_call(
            _Req("a2", "read_article", {"article_id": 101, "section_title": "A"}), _handler
        )
        a3 = await mw.awrap_tool_call(
            _Req("a3", "read_article", {"article_id": 101, "section_title": "B"}), _handler
        )
        a4 = await mw.awrap_tool_call(
            _Req("a4", "read_article", {"article_id": 101, "char_offset": 6000}), _handler
        )
        assert isinstance(a1, ToolMessage) and a1.content == "ok"
        assert isinstance(a2, ToolMessage) and a2.content == "ok"
        assert isinstance(a3, ToolMessage) and "本轮已多次读取文章 #101" in str(a3.content)
        assert isinstance(a4, ToolMessage) and a4.content == "ok"


def test_langfuse_v4_otlp_payload_emits_model_io_ttft_tags_and_multi_round_spans() -> None:
    trace = TurnTrace(
        thread_id="u1:c42",
        uid=1,
        role="admin",
        conversation_id=42,
        kind="stream",
        message_preview="帮我查下文章并打开首页",
        model="deepseek-v4.1-flash",
    )
    trace.record_update(
        {
            "agent": {
                "messages": [
                    AIMessage(
                        content="",
                        tool_calls=[
                            {
                                "id": "call_1",
                                "name": "search_articles",
                                "args": {"query": "RAG", "secret": "sk-1234567890abcdefghij"},
                            }
                        ],
                        usage_metadata={
                            "input_tokens": 1200,
                            "output_tokens": 40,
                            "total_tokens": 1240,
                            "input_token_details": {"cache_read": 900},
                        },
                        response_metadata={
                            "provider_billing": {"provider_cost_usd": 0.0012}
                        },
                    )
                ]
            }
        }
    )
    trace.record_update(
        {
            "tools": {
                "messages": [
                    ToolMessage(
                        content="命中文章 #137 RAG 实践",
                        name="search_articles",
                        tool_call_id="call_1",
                    )
                ]
            }
        }
    )
    trace.mark_token("找到啦，")
    trace.record_update(
        {
            "agent": {
                "messages": [
                    AIMessage(
                        content="找到啦，推荐看文章 #137。",
                        usage_metadata={
                            "input_tokens": 1500,
                            "output_tokens": 60,
                            "total_tokens": 1560,
                            "input_token_details": {"cache_read": 1100},
                        },
                    )
                ]
            }
        }
    )

    rec = {
        **trace.to_record(),
        "tool_calls": list(trace.tool_calls),
        "llm_rounds": list(trace.llm_rounds),
        "provider": "opencode",
        "temperature": 0.7,
        "max_tokens": 8192,
    }
    payload = build_otlp_payload(rec, now_ns=1_735_700_000_000_000_000)
    spans = payload["resourceSpans"][0]["scopeSpans"][0]["spans"]
    by_name = {s["name"]: _span_attrs(s) for s in spans}

    assert set(by_name.keys()) == {
        "agent.run",
        "gen_ai.chat#1",
        "gen_ai.chat#2",
        "gen_ai.execute_tool:search_articles",
    }

    root = by_name["agent.run"]
    assert root["langfuse.observation.type"] == "agent"
    assert root["langfuse.observation.input"] == "帮我查下文章并打开首页"
    assert "找到啦" in root["langfuse.observation.output"]
    assert "role:admin" in root["langfuse.trace.tags"]
    assert "tools" in root["langfuse.trace.tags"]
    assert root["langfuse.environment"] == "production"

    gen1 = by_name["gen_ai.chat#1"]
    assert gen1["langfuse.observation.type"] == "generation"
    assert gen1["langfuse.observation.model.name"] == "deepseek-v4.1-flash"
    assert gen1["gen_ai.response.model"] == "deepseek-v4.1-flash"
    assert gen1["gen_ai.system"] == "opencode"
    assert '"temperature": 0.7' in gen1["langfuse.observation.model.parameters"]
    assert '"total": 0.0012' in gen1["langfuse.observation.cost_details"]
    assert gen1["langfuse.user.id"] == "1"

    gen2 = by_name["gen_ai.chat#2"]
    assert gen2["langfuse.observation.completion_start_time"].endswith("Z")
    assert "推荐看文章 #137" in gen2["langfuse.observation.output"]

    tool_attrs = by_name["gen_ai.execute_tool:search_articles"]
    assert tool_attrs["langfuse.observation.type"] == "tool"
    assert "RAG" in tool_attrs["langfuse.observation.input"]
    assert "sk-1234567890" not in tool_attrs["langfuse.observation.input"]
    assert "命中文章 #137" in tool_attrs["langfuse.observation.output"]


def test_online_scorer_penalizes_status_errors_and_repeated_tools() -> None:
    scored = score_trace_deterministic(
        {
            "trace_id": "t_repeat_err",
            "status": "ok",
            "rounds": 4,
            "duration_ms": 5000,
            "input_tokens": 1000,
            "cache_read_tokens": 800,
            "tool_calls": [
                {"name": "search_articles", "status": "success"},
                {"name": "search_articles", "status": "success"},
                {"name": "search_articles", "status": "success"},
                {"name": "search_articles", "status": "error"},
            ],
        }
    )
    # 1.0 - 0.25 (1 error) - 0.15 (1 extra round) - 0.20 (2 excess repeats) = 0.40
    assert scored.scores["online_tool_efficiency"] == 0.4
    assert any("tool_errors=1" in n for n in scored.notes)
    assert any("repeat_tools=search_articlesx4" in n for n in scored.notes)
