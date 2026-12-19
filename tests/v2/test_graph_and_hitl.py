"""End-to-end LangGraph 3-node graph tests: parallel Tier 0, direct Tier 1, HITL Tier 2."""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from typing import Any

import pytest
from langchain_core.callbacks import AsyncCallbackManagerForLLMRun, CallbackManagerForLLMRun
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.tools import BaseTool, StructuredTool
from langgraph.checkpoint.memory import MemorySaver
from pydantic import BaseModel

from agent.v2.graph import build_graph, build_hitl_resume_command, format_interrupt_proposal
from agent.v2.state import Role


class _ScriptedChatModel(BaseChatModel):
    """Deterministic async chat model replaying scripted AIMessage turns."""

    responses: list[AIMessage]
    cursor: int = 0

    @property
    def _llm_type(self) -> str:
        return "scripted-v2-test"

    def bind_tools(self, tools: Sequence[Any], **kwargs: Any) -> _ScriptedChatModel:
        return self

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: CallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> ChatResult:
        msg = self.responses[self.cursor]
        self.cursor += 1
        return ChatResult(generations=[ChatGeneration(message=msg)])

    async def _agenerate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: AsyncCallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> ChatResult:
        return self._generate(messages, stop=stop)


class _ActionArgs(BaseModel):
    action: str
    ids: list[int]


class _DeleteArgs(BaseModel):
    ids: list[int]


def _make_tools(executed: list[str]) -> list[BaseTool]:
    async def search_articles(query: str = "") -> str:
        await asyncio.sleep(0.02)
        executed.append(f"search:{query}")
        return f"找到关于 {query} 的文章"

    async def my_action(action: str, ids: list[int]) -> str:
        executed.append(f"my_action:{action}:{ids}")
        return f"已执行 {action} -> {ids}"

    async def my_delete_notifications(ids: list[int]) -> str:
        executed.append(f"my_delete_notifications:{ids}")
        return f"已删除通知 -> {ids}"

    return [
        StructuredTool.from_function(
            coroutine=search_articles,
            name="search_articles",
            description="search",
        ),
        StructuredTool.from_function(
            coroutine=my_action,
            name="my_action",
            description="personal action",
            args_schema=_ActionArgs,
        ),
        StructuredTool.from_function(
            coroutine=my_delete_notifications,
            name="my_delete_notifications",
            description="delete notifications",
            args_schema=_DeleteArgs,
        ),
    ]


@pytest.mark.anyio
async def test_parallel_tier0_and_direct_tier1_skip_approval() -> None:
    executed: list[str] = []
    model = _ScriptedChatModel(
        responses=[
            AIMessage(
                content="",
                tool_calls=[
                    {"id": "c1", "name": "search_articles", "args": {"query": "rust"}},
                    {"id": "c2", "name": "search_articles", "args": {"query": "langgraph"}},
                    {"id": "c3", "name": "my_action", "args": {"action": "favorite", "ids": [42]}},
                ],
            ),
            AIMessage(content="已经帮你查好并收藏了文章 #42！"),
        ]
    )
    graph = build_graph(
        model=model,
        tools=_make_tools(executed),
        role=Role.USER,
        checkpointer=MemorySaver(),
    )
    result = await graph.ainvoke(
        {"messages": [HumanMessage(content="搜两篇文章并收藏 #42")]},
        config={"configurable": {"thread_id": "u1:c1"}},
    )
    reply = result["messages"][-1].content
    assert "收藏了文章 #42" in reply
    assert "search:rust" in executed
    assert "search:langgraph" in executed
    assert "my_action:favorite:[42]" in executed


@pytest.mark.anyio
async def test_tier2_interrupts_before_write_and_executes_only_after_approve() -> None:
    executed: list[str] = []
    model = _ScriptedChatModel(
        responses=[
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "id": "del1",
                        "name": "my_delete_notifications",
                        "args": {"ids": [9]},
                    }
                ],
            ),
            AIMessage(content="通知 #9 已删除。"),
        ]
    )
    graph = build_graph(
        model=model,
        tools=_make_tools(executed),
        role=Role.USER,
        checkpointer=MemorySaver(),
    )
    cfg = {"configurable": {"thread_id": "u1:c2"}}

    paused = await graph.ainvoke(
        {"messages": [HumanMessage(content="删除通知 #9")]},
        config=cfg,
    )
    assert "__interrupt__" in paused
    assert executed == []  # Zero writes before explicit approval!

    resumed = await graph.ainvoke(build_hitl_resume_command("approve"), config=cfg)
    assert executed == ["my_delete_notifications:[9]"]
    assert "已删除" in resumed["messages"][-1].content


@pytest.mark.anyio
async def test_tier2_rejection_skips_write_and_lets_agent_respond() -> None:
    executed: list[str] = []
    model = _ScriptedChatModel(
        responses=[
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "id": "del2",
                        "name": "my_delete_notifications",
                        "args": {"ids": [10]},
                    }
                ],
            ),
            AIMessage(content="好的，已取消删除，保留通知 #10。"),
        ]
    )
    graph = build_graph(
        model=model,
        tools=_make_tools(executed),
        role=Role.USER,
        checkpointer=MemorySaver(),
    )
    cfg = {"configurable": {"thread_id": "u1:c3"}}

    await graph.ainvoke({"messages": [HumanMessage(content="删通知 #10")]}, config=cfg)
    assert executed == []

    resumed = await graph.ainvoke(
        build_hitl_resume_command("reject", feedback="先留着"),
        config=cfg,
    )
    assert executed == []
    assert "取消删除" in resumed["messages"][-1].content


@pytest.mark.anyio
async def test_mixed_batch_hitl_excludes_readonly_from_proposal_and_executes_on_reject() -> None:
    executed: list[str] = []
    model = _ScriptedChatModel(
        responses=[
            AIMessage(
                content="",
                tool_calls=[
                    {"id": "read1", "name": "search_articles", "args": {"query": "rust"}},
                    {
                        "id": "del3",
                        "name": "my_delete_notifications",
                        "args": {"ids": [12]},
                    },
                ],
            ),
            AIMessage(content="文章已查到，通知 #12 保留未删。"),
        ]
    )
    graph = build_graph(
        model=model,
        tools=_make_tools(executed),
        role=Role.USER,
        checkpointer=MemorySaver(),
    )
    cfg = {"configurable": {"thread_id": "u1:c4"}}

    paused = await graph.ainvoke(
        {"messages": [HumanMessage(content="搜 Rust 文章并删通知 #12")]},
        config=cfg,
    )
    assert "__interrupt__" in paused
    proposal = format_interrupt_proposal(paused["__interrupt__"][0].value)
    assert [item["tool"] for item in proposal["items"]] == ["my_delete_notifications"]
    assert "search_articles" not in str(proposal)

    resumed = await graph.ainvoke(build_hitl_resume_command("reject"), config=cfg)
    assert executed == ["search:rust"]
    assert "保留未删" in resumed["messages"][-1].content
