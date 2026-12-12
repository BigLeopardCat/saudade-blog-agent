"""Textbook 3-node LangGraph StateGraph for Saudade Agent v2.

Topology:
    START -> agent
    agent -> tools      (Tier 0 reads / Tier 1 low-risk writes, native parallel execution)
    agent -> approval   (Tier 2 high-risk writes, native `interrupt()` HITL)
    agent -> END        (plain assistant response, streamed end-to-end)
    tools -> agent
    approval -> tools   (on user approval via `Command(resume={"decision": "approve"})`)
    approval -> agent   (on user rejection/feedback via `Command(resume={"decision": "reject"})`)
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any, Literal

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, AnyMessage, SystemMessage, ToolMessage
from langchain_core.runnables import RunnableConfig
from langchain_core.tools import BaseTool
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph
from langgraph.prebuilt import ToolNode
from langgraph.types import Command, interrupt

from agent.v2.policy import build_proposal, classify_risk
from agent.v2.prompt import build_system_prompt
from agent.v2.state import AgentState, RiskTier, Role

# Keep recent window bounded while preserving complete AI+Tool call pairs.
MAX_HISTORY_MESSAGES = 36


def _window_messages(
    messages: Sequence[AnyMessage],
    limit: int = MAX_HISTORY_MESSAGES,
) -> list[AnyMessage]:
    """Slice recent messages without stranding orphan ToolMessages at the start."""
    if len(messages) <= limit:
        return list(messages)
    trimmed = list(messages[-limit:])
    while trimmed and isinstance(trimmed[0], ToolMessage):
        trimmed.pop(0)
    return trimmed


def _extract_client_actions(messages: Sequence[AnyMessage]) -> list[dict[str, Any]]:
    actions: list[dict[str, Any]] = []
    for msg in messages:
        if isinstance(msg, ToolMessage) and isinstance(msg.artifact, dict):
            action = msg.artifact.get("client_action")
            if isinstance(action, dict):
                actions.append(action)
    return actions


def _split_tool_calls(
    tool_calls: Sequence[Any],
    *,
    strict_approval: bool,
) -> tuple[list[Any], list[Any]]:
    """Partition an AIMessage's tool calls into `(safe_calls, high_risk_calls)`."""
    safe: list[Any] = []
    high_risk: list[Any] = []
    for call in tool_calls:
        tier = classify_risk(call["name"], call.get("args"), strict_mode=strict_approval)
        if tier is RiskTier.TIER_2_HIGH_WRITE:
            high_risk.append(call)
        else:
            safe.append(call)
    return safe, high_risk


def _cancel_reason(decision: Any) -> str:
    feedback = ""
    if isinstance(decision, dict) and isinstance(decision.get("feedback"), str):
        feedback = decision["feedback"].strip()
    if feedback:
        return f"用户取消了本次操作，并补充说明：{feedback}"
    return "用户取消了本次操作，未执行任何写入。"


async def _reject_update(
    *,
    tool_node: ToolNode | None,
    safe_calls: list[Any],
    high_risk_calls: list[Any],
    decision: Any,
    config: RunnableConfig,
) -> dict[str, Any]:
    reason = _cancel_reason(decision)
    safe_messages: list[AnyMessage] = []
    if safe_calls and tool_node is not None:
        safe_result = await tool_node.ainvoke(
            {"messages": [AIMessage(content="", tool_calls=safe_calls)]},
            config=config,
        )
        safe_messages = list(safe_result.get("messages", []))
    cancelled_messages = [
        ToolMessage(
            content=reason,
            name=call["name"],
            tool_call_id=call["id"],
            status="error",
        )
        for call in high_risk_calls
    ]
    return {
        "messages": safe_messages + cancelled_messages,
        "client_actions": _extract_client_actions(safe_messages),
    }


def build_graph(
    *,
    model: BaseChatModel,
    tools: Sequence[BaseTool],
    role: Role,
    checkpointer: BaseCheckpointSaver[Any] | None = None,
    strict_approval: bool = False,
) -> CompiledStateGraph[Any, Any, Any, Any]:
    """Compile the canonical 3-node v2 LangGraph agent for a fixed caller role."""
    system_message = SystemMessage(content=build_system_prompt(role))
    tool_list = list(tools)
    bound_model = model.bind_tools(tool_list) if tool_list else model
    tool_node = ToolNode(tool_list) if tool_list else None

    async def agent_node(state: AgentState, config: RunnableConfig) -> dict[str, Any]:
        history = _window_messages(state.get("messages", []))
        prompt_messages: list[AnyMessage] = [system_message]
        summary = (state.get("summary") or "").strip()
        if summary:
            prompt_messages.append(SystemMessage(content=f"较早对话摘要：\n{summary}"))
        prompt_messages.extend(history)
        response = await bound_model.ainvoke(prompt_messages, config=config)
        return {"messages": [response], "client_actions": []}

    def route_after_agent(state: AgentState) -> Literal["tools", "approval", "__end__"]:
        messages = state.get("messages", [])
        if not messages:
            return "__end__"
        last = messages[-1]
        if not isinstance(last, AIMessage) or not last.tool_calls:
            return "__end__"
        _, high_risk = _split_tool_calls(last.tool_calls, strict_approval=strict_approval)
        return "approval" if high_risk else "tools"

    async def tools_node(state: AgentState, config: RunnableConfig) -> dict[str, Any]:
        if tool_node is None:
            return {"messages": []}
        result = await tool_node.ainvoke(state, config=config)
        new_messages: list[AnyMessage] = list(result.get("messages", []))
        return {
            "messages": new_messages,
            "client_actions": _extract_client_actions(new_messages),
        }

    async def approval_node(
        state: AgentState,
        config: RunnableConfig,
    ) -> Command[Literal["tools", "agent"]]:
        messages = state.get("messages", [])
        last = messages[-1]
        tool_calls = list(last.tool_calls) if isinstance(last, AIMessage) else []
        safe_calls, high_risk_calls = _split_tool_calls(
            tool_calls, strict_approval=strict_approval
        )
        if not high_risk_calls:
            return Command(goto="tools")

        # Only Tier 2 calls ever enter the confirmation card; Tier 0/1 reads never require approval.
        proposal = build_proposal(high_risk_calls)
        decision = interrupt(proposal.to_dict())

        approved = (
            isinstance(decision, dict)
            and str(decision.get("decision", "")).strip().lower() == "approve"
        )
        if approved:
            return Command(goto="tools")

        update = await _reject_update(
            tool_node=tool_node,
            safe_calls=safe_calls,
            high_risk_calls=high_risk_calls,
            decision=decision,
            config=config,
        )
        return Command(goto="agent", update=update)

    builder: StateGraph[AgentState] = StateGraph(AgentState)
    builder.add_node("agent", agent_node)
    builder.add_node("tools", tools_node)
    builder.add_node("approval", approval_node)
    builder.add_edge(START, "agent")
    builder.add_conditional_edges(
        "agent",
        route_after_agent,
        {"tools": "tools", "approval": "approval", END: END},
    )
    builder.add_edge("tools", "agent")
    return builder.compile(checkpointer=checkpointer)
