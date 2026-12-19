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

from agent.v2.middleware import inject_ephemeral_context
from agent.v2.policy import build_proposal, classify_risk
from agent.v2.prompt import build_system_prompt
from agent.v2.state import AgentState, RiskTier, Role, RunContext, current_run_context

# Deterministic stride-based hysteresis window: keep prompt prefix 100% static for
# `HISTORY_STRIDE` consecutive messages before advancing, preserving KV Prompt Cache hits.
HISTORY_LOW_WATER = 24
HISTORY_STRIDE = 16
HISTORY_HIGH_WATER = HISTORY_LOW_WATER + HISTORY_STRIDE
ABANDONED_HITL_NOTE = "用户未确认该操作，已转向新话题。"


def find_dangling_tool_calls(messages: Sequence[AnyMessage]) -> list[dict[str, Any]]:
    """Return tool calls from AIMessages that have no matching ToolMessage in `messages`."""
    answered_ids = {
        str(msg.tool_call_id)
        for msg in messages
        if isinstance(msg, ToolMessage) and msg.tool_call_id
    }
    dangling: list[dict[str, Any]] = []
    for msg in messages:
        if not isinstance(msg, AIMessage) or not msg.tool_calls:
            continue
        for call in msg.tool_calls:
            cid = str(call.get("id") or "")
            if cid and cid not in answered_ids:
                dangling.append(dict(call))
    return dangling


def build_abandoned_tool_messages(calls: Sequence[dict[str, Any]]) -> list[ToolMessage]:
    """Build cancellation ToolMessages closing out abandoned HITL / interrupted tool calls."""
    return [
        ToolMessage(
            content=ABANDONED_HITL_NOTE,
            name=str(call.get("name") or ""),
            tool_call_id=str(call.get("id") or ""),
            status="error",
        )
        for call in calls
        if str(call.get("id") or "")
    ]


def _sanitize_tool_sequence(messages: Sequence[AnyMessage]) -> list[AnyMessage]:
    """Ensure every ToolMessage follows its AIMessage and no AIMessage has dangling tool_calls."""
    answered_ids = {
        str(msg.tool_call_id)
        for msg in messages
        if isinstance(msg, ToolMessage) and msg.tool_call_id
    }
    known_call_ids: set[str] = set()
    cleaned: list[AnyMessage] = []
    for msg in messages:
        if isinstance(msg, ToolMessage):
            if msg.tool_call_id and str(msg.tool_call_id) in known_call_ids:
                cleaned.append(msg)
            continue
        cleaned.append(msg)
        if isinstance(msg, AIMessage) and msg.tool_calls:
            missing: list[dict[str, Any]] = []
            for call in msg.tool_calls:
                cid = str(call.get("id") or "")
                if not cid:
                    continue
                known_call_ids.add(cid)
                if cid not in answered_ids:
                    missing.append(dict(call))
            if missing:
                cleaned.extend(build_abandoned_tool_messages(missing))
    return cleaned


def _window_messages(
    messages: Sequence[AnyMessage],
    *,
    high_water: int = HISTORY_HIGH_WATER,
    stride: int = HISTORY_STRIDE,
) -> list[AnyMessage]:
    """Slice recent messages in KV-cache-friendly strides without breaking AI+Tool pairs."""
    total = len(messages)
    if total <= high_water:
        return _sanitize_tool_sequence(messages)
    step = max(1, stride)
    blocks = (total - high_water + step - 1) // step
    start = blocks * step
    return _sanitize_tool_sequence(messages[start:])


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
        prompt_history = inject_ephemeral_context(history, current_run_context())
        prompt_messages: list[AnyMessage] = [system_message, *prompt_history]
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

    builder: StateGraph[AgentState, RunContext, AgentState, AgentState] = StateGraph(
        AgentState,
        context_schema=RunContext,
    )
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
