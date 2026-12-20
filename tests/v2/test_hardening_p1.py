"""Regression tests for v2 P1/P2 architectural hardening.

Covers:
1. Abandoned HITL interrupt healing (no dangling AIMessage tool_calls -> HTTP 400 deadlock).
2. Stale / duplicate approval resume guard.
3. KV-cache-friendly stride hysteresis window & orphan tool-call sanitization.
4. V2Runtime shared LLM httpx.AsyncClient pooling & lifecycle cleanup.
5. Non-blocking worker-thread parallel semantic_search in search_articles.
6. Deterministic LangGraph-step Idempotency-Key derivation.
"""

from __future__ import annotations

import json
import threading
from typing import Any

import httpx
import pytest
from langchain_core.messages import AIMessage, AnyMessage, HumanMessage, ToolMessage
from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.memory import MemorySaver
from langgraph.types import Command

from agent.v2.client import BlogV1Client
from agent.v2.graph import (
    ABANDONED_HITL_NOTE,
    HISTORY_HIGH_WATER,
    HISTORY_STRIDE,
    _window_messages,
    find_dangling_tool_calls,
)
from agent.v2.router import V2Runtime, _stream_graph
from agent.v2.state import CallerIdentity, Role
from agent.v2.tools.me import make_idempotency_key
from agent.v2.tools.public import _run_search_articles


class _FakeSequenceModel:
    """Minimal chat model stub recording exact prompt sequences sent to the provider."""

    def __init__(self, responses: list[AIMessage]) -> None:
        self._responses = list(responses)
        self.seen_prompts: list[list[AnyMessage]] = []

    def bind_tools(self, tools: list[Any], **kwargs: Any) -> _FakeSequenceModel:
        _ = (tools, kwargs)
        return self

    async def ainvoke(
        self,
        messages: list[AnyMessage],
        config: RunnableConfig | None = None,
    ) -> AIMessage:
        _ = config
        self.seen_prompts.append(list(messages))
        return self._responses.pop(0)


async def _collect_sse(gen: Any) -> list[tuple[str, dict[str, Any]]]:
    events: list[tuple[str, dict[str, Any]]] = []
    async for raw in gen:
        event = ""
        data: dict[str, Any] = {}
        for line in raw.splitlines():
            if line.startswith("event:"):
                event = line.split(":", 1)[1].strip()
            elif line.startswith("data:"):
                data = json.loads(line.split(":", 1)[1].strip())
        if event:
            events.append((event, data))
    return events


@pytest.mark.anyio
async def test_abandoned_hitl_heals_before_new_turn_and_blocks_stale_approval() -> None:
    model = _FakeSequenceModel(
        [
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "id": "call_del_42",
                        "name": "admin_delete_records",
                        "args": {"resource": "article", "ids": [42]},
                    }
                ],
            ),
            AIMessage(content="好的，那我们聊聊别的！"),
        ]
    )
    runtime = V2Runtime(model_factory=lambda: model, checkpointer=MemorySaver())  # type: ignore[arg-type, return-value]
    caller = CallerIdentity(uid=1, role=Role.ADMIN, conversation_id=77)

    # Turn 1 triggers Tier 2 HITL interrupt.
    ev1 = await _collect_sse(
        _stream_graph(
            runtime,
            caller,
            {"messages": [HumanMessage(content="删除文章 42")]},
            kind="stream",
            message_preview="删除文章 42",
        )
    )
    assert any(name == "approval_request" for name, _ in ev1)

    # Turn 2: user abandons confirmation card and sends a brand-new message directly.
    ev2 = await _collect_sse(
        _stream_graph(
            runtime,
            caller,
            {"messages": [HumanMessage(content="算了先聊聊别的")]},
            kind="stream",
            message_preview="算了先聊聊别的",
        )
    )
    assert any(name == "done" for name, _ in ev2)
    assert len(model.seen_prompts) == 2

    prompt2 = model.seen_prompts[1]
    assert find_dangling_tool_calls(prompt2) == []
    tool_msgs = [m for m in prompt2 if isinstance(m, ToolMessage)]
    assert len(tool_msgs) == 1
    assert tool_msgs[0].tool_call_id == "call_del_42"
    assert tool_msgs[0].content == ABANDONED_HITL_NOTE
    assert isinstance(prompt2[-1], HumanMessage)
    assert str(prompt2[-1].content).endswith("算了先聊聊别的")

    # Stale approval click after the turn already moved on should short-circuit safely.
    ev3 = await _collect_sse(
        _stream_graph(
            runtime,
            caller,
            Command(resume={"decision": "approve", "feedback": ""}),
            kind="approval",
            message_preview="decision=approve",
            hitl_decision="approve",
        )
    )
    assert any(name == "done" and "已处理或已过期" in str(data.get("reply")) for name, data in ev3)
    assert len(model.seen_prompts) == 2  # No extra LLM call triggered.
    await runtime.aclose()


def test_hysteresis_window_keeps_prefix_static_across_stride_and_sanitizes_orphans() -> None:
    msgs: list[AnyMessage] = [
        HumanMessage(content=f"m{i}") if i % 2 == 0 else AIMessage(content=f"m{i}")
        for i in range(HISTORY_HIGH_WATER + HISTORY_STRIDE + 5)
    ]

    # Below or at high water: keep full prefix from m0.
    w_exact = _window_messages(msgs[:HISTORY_HIGH_WATER])
    assert w_exact[0].content == "m0"
    assert len(w_exact) == HISTORY_HIGH_WATER

    # Across the entire next stride (HIGH+1 .. HIGH+STRIDE), the window start MUST NOT shift!
    w_first = _window_messages(msgs[: HISTORY_HIGH_WATER + 1])
    w_mid = _window_messages(msgs[: HISTORY_HIGH_WATER + 8])
    w_last = _window_messages(msgs[: HISTORY_HIGH_WATER + HISTORY_STRIDE])
    assert w_first[0].content == f"m{HISTORY_STRIDE}"
    assert w_mid[0].content == f"m{HISTORY_STRIDE}"
    assert w_last[0].content == f"m{HISTORY_STRIDE}"
    assert [m.content for m in w_last[: len(w_first)]] == [m.content for m in w_first]

    # Once past HIGH+STRIDE, advance by one clean stride block.
    w_next_block = _window_messages(msgs[: HISTORY_HIGH_WATER + HISTORY_STRIDE + 1])
    assert w_next_block[0].content == f"m{HISTORY_STRIDE * 2}"

    # Orphan ToolMessage at start is dropped; dangling AIMessage tool_call is sanitized.
    dirty: list[AnyMessage] = [
        ToolMessage(content="orphan", name="search_articles", tool_call_id="old_1"),
        HumanMessage(content="hi"),
        AIMessage(
            content="",
            tool_calls=[{"id": "dangling_1", "name": "admin_manage_article", "args": {}}],
        ),
        HumanMessage(content="next"),
    ]
    cleaned = _window_messages(dirty)
    assert isinstance(cleaned[0], HumanMessage)
    assert find_dangling_tool_calls(cleaned) == []
    assert any(isinstance(m, ToolMessage) and m.tool_call_id == "dangling_1" for m in cleaned)


@pytest.mark.anyio
async def test_v2_runtime_reuses_and_closes_shared_llm_http_client() -> None:
    runtime = V2Runtime()
    c1 = runtime._get_llm_http_client()
    c2 = runtime._get_llm_http_client()
    assert c1 is not None
    assert c1 is c2
    assert not c1.is_closed

    await runtime.aclose()
    assert c1.is_closed
    assert runtime._llm_http_client is None


@pytest.mark.anyio
async def test_search_articles_runs_semantic_search_in_worker_thread_in_parallel() -> None:
    main_thread_id = threading.get_ident()
    worker_thread_ids: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/v1/public/articles"
        return httpx.Response(
            200,
            json={
                "data": [
                    {
                        "id": 9,
                        "title": "Tokio 调度解析",
                        "url": "/article/9",
                        "summary": "深入解析异步调度",
                        "stats": {"views": 10, "likes": 2, "comments": 0},
                    }
                ],
                "meta": {"total": 1},
            },
        )

    client = BlogV1Client(
        base_url="http://127.0.0.1:3000",
        transport=httpx.MockTransport(handler),
    )

    def fake_semantic(query: str, limit: int) -> list[dict[str, Any]]:
        _ = (query, limit)
        worker_thread_ids.append(threading.get_ident())
        return [
            {
                "id": 9,
                "title": "Tokio 调度解析",
                "section_path": "调度器",
                "snippet": "工作窃取队列实现细节",
            }
        ]

    out = await _run_search_articles(client, fake_semantic, query="Tokio 调度", limit=5)
    await client.aclose()
    assert "Tokio 调度解析" in out
    assert "工作窃取队列实现细节" in out
    assert len(worker_thread_ids) == 1
    assert worker_thread_ids[0] != main_thread_id


def test_make_idempotency_key_is_deterministic_per_langgraph_step() -> None:
    cfg_step2: RunnableConfig = {
        "configurable": {"thread_id": "u1:c5", "checkpoint_map": {"": "ckpt-aaa"}},
        "metadata": {"langgraph_step": 2},
    }
    cfg_step4: RunnableConfig = {
        "configurable": {"thread_id": "u1:c5", "checkpoint_map": {"": "ckpt-bbb"}},
        "metadata": {"langgraph_step": 4},
    }
    k1 = make_idempotency_key(cfg_step2, "todo-create", payload={"text": "买牛奶"})
    k2 = make_idempotency_key(cfg_step2, "todo-create", payload={"text": "买牛奶"})
    k_diff_payload = make_idempotency_key(cfg_step2, "todo-create", payload={"text": "写周报"})
    k_diff_step = make_idempotency_key(cfg_step4, "todo-create", payload={"text": "买牛奶"})
    k_direct_a = make_idempotency_key(None, "todo-create", payload={"text": "买牛奶"})
    k_direct_b = make_idempotency_key(None, "todo-create", payload={"text": "买牛奶"})

    assert k1 == k2
    assert k1 != k_diff_payload
    assert k1 != k_diff_step
    assert k_direct_a != k_direct_b
    assert 8 <= len(k1) <= 120


@pytest.mark.anyio
async def test_pending_confirmation_and_checkpoint_cleanup_endpoints(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import time

    import jwt
    from fastapi import FastAPI

    from agent.v2.router import router as v2_router
    from config.settings import settings

    secret = "test-checkpoint-secret-key-32-bytes!!"
    monkeypatch.setattr(settings, "agent_assertion_secret", secret)

    model = _FakeSequenceModel(
        [
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "id": "call_del_99",
                        "name": "admin_delete_records",
                        "args": {"resource": "article", "ids": [99]},
                    }
                ],
            )
        ]
    )
    runtime = V2Runtime(model_factory=lambda: model, checkpointer=MemorySaver())  # type: ignore[arg-type, return-value]
    caller = CallerIdentity(uid=1, role=Role.ADMIN, conversation_id=501)
    await _collect_sse(
        _stream_graph(
            runtime,
            caller,
            {"messages": [HumanMessage(content="删除文章 99")]},
            kind="stream",
            message_preview="删除文章 99",
        )
    )

    app = FastAPI()
    app.include_router(v2_router)
    app.state.v2_runtime = runtime

    agent_tok = jwt.encode(
        {"sub": 1, "role": "admin", "aud": "agent", "exp": int(time.time()) + 300},
        secret,
        algorithm="HS256",
    )
    delete_tok = jwt.encode(
        {
            "sub": 1,
            "aud": "agent-checkpoint",
            "exp": int(time.time()) + 300,
            "checkpoint": {"conversation_id": 501, "operation": "delete_conversation"},
        },
        secret,
        algorithm="HS256",
    )
    wrong_aud_drop_tok = jwt.encode(
        {
            "sub": 1,
            "aud": "agent",
            "exp": int(time.time()) + 300,
            "checkpoint": {"conversation_id": 501, "operation": "drop_turn", "turn_id": "t-1"},
        },
        secret,
        algorithm="HS256",
    )
    drop_tok = jwt.encode(
        {
            "sub": 1,
            "aud": "agent-checkpoint",
            "exp": int(time.time()) + 300,
            "checkpoint": {"conversation_id": 501, "operation": "drop_turn", "turn_id": "t-1"},
        },
        secret,
        algorithm="HS256",
    )

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        r_pending = await client.post(
            "/tasks/confirmation",
            headers={"X-Agent-Assertion": agent_tok},
            json={"conversation_id": 501},
        )
        assert r_pending.status_code == 200
        body = r_pending.json()
        assert body["task_id"] == "v2-call_del_99"
        assert body["confirmation"]["task_id"] == "v2-call_del_99"
        assert body["confirmation"]["v2"] is True

        # Wrong conversation_id on checkpoint delete must be rejected with 401.
        r_bad = await client.delete(
            "/checkpoint/999",
            headers={"X-Agent-Assertion": delete_tok},
        )
        assert r_bad.status_code == 401

        # Wrong audience (`aud="agent"`) must be rejected with 401; Rust signs `agent-checkpoint`.
        r_wrong_aud = await client.post(
            "/checkpoint/501/drop_turn",
            headers={"X-Agent-Assertion": wrong_aud_drop_tok},
            json={"uid": 1, "turn_id": "t-1"},
        )
        assert r_wrong_aud.status_code == 401

        r_drop = await client.post(
            "/checkpoint/501/drop_turn",
            headers={"X-Agent-Assertion": drop_tok},
            json={"uid": 1, "turn_id": "t-1"},
        )
        assert r_drop.status_code == 200 and r_drop.json().get("dropped") is True

        r_del = await client.delete(
            "/checkpoint/501",
            headers={"X-Agent-Assertion": delete_tok},
        )
        assert r_del.status_code == 200 and r_del.json() == {"deleted": True}

        # After thread deletion, pending confirmation returns null cleanly.
        r_after = await client.post(
            "/tasks/confirmation",
            headers={"X-Agent-Assertion": agent_tok},
            json={"conversation_id": 501},
        )
        assert r_after.status_code == 200
        assert r_after.json() == {"task_id": None, "confirmation": None}
    await runtime.aclose()
