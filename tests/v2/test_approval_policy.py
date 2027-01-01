"""Offline tests for configurable per-run HITL approval policy and immutable safety floor."""

from __future__ import annotations

import asyncio
from typing import Any

from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage, HumanMessage
from langchain_core.tools import tool
from langgraph.checkpoint.memory import MemorySaver

from agent.v2.graph import build_graph, build_hitl_resume_command
from agent.v2.policy import (
    IMMUTABLE_CONFIRM_TOOLS,
    ApprovalItem,
    ApprovalPolicy,
    ApprovalProposal,
    is_immutable_confirm_tool,
    is_relaxable_tool,
    requires_confirmation,
)
from agent.v2.registry import AutonomyLevel, ToolRegistry, ToolSpec
from agent.v2.state import CallerIdentity, RiskTier, Role, RunContext


def test_approval_policy_clamps_immutable_floor_and_unknown_tools() -> None:
    policy = ApprovalPolicy.from_mapping({
        "preset": "TRUST",
        "overrides": {
            "my_delete_notifications": "auto",
            "my_action": "ask",
            "admin_delete_records": "auto",
            "admin_sanction_account": "auto",
            "admin_publish_announcement": "auto",
            "generate_image": "auto",
            "iot_send_command": "auto",
            "unknown_mcp_tool": "auto",
            "search_articles": "ask",
        },
        "session_allow": [
            "my_delete_notifications",
            "admin_delete_records",
            "unknown_mcp_tool",
        ],
    })
    assert policy.preset == "trust"
    assert policy.override_for("my_delete_notifications") == "auto"
    assert policy.override_for("my_action") == "ask"
    # Immutable floor & unknown tools can never be relaxed to auto
    for locked in IMMUTABLE_CONFIRM_TOOLS:
        assert policy.override_for(locked) is None
        assert locked not in policy.session_allow
        assert is_immutable_confirm_tool(locked)
        assert not is_relaxable_tool(locked)
    assert policy.override_for("unknown_mcp_tool") is None
    assert policy.override_for("search_articles") is None
    assert policy.session_allow == frozenset({"my_delete_notifications"})


def test_requires_confirmation_precedence_matrix() -> None:
    # Balanced (default): Tier 1 auto, Tier 2 confirm
    assert not requires_confirmation("my_action")
    assert requires_confirmation("my_delete_notifications")
    assert requires_confirmation("admin_delete_records")
    # Read-only sub-action never interrupts even under strict preset
    strict = ApprovalPolicy(preset="strict")
    assert not requires_confirmation("manage_schedule", {"action": "list"}, policy=strict)
    assert requires_confirmation("manage_schedule", {"action": "create"}, policy=strict)
    assert requires_confirmation("my_action", {"action": "favorite"}, policy=strict)
    # Trust preset relaxes my_delete_notifications, keeps immutable floor locked
    trust = ApprovalPolicy(preset="trust")
    assert not requires_confirmation("my_delete_notifications", policy=trust)
    assert not requires_confirmation("cancel_schedule", policy=trust)
    for locked in IMMUTABLE_CONFIRM_TOOLS:
        assert requires_confirmation(locked, policy=trust)
    assert requires_confirmation("unknown_external_tool", policy=trust)
    # Per-tool override overrides preset
    ask_override = ApprovalPolicy.from_mapping({
        "preset": "trust",
        "overrides": {"my_delete_notifications": "ask"},
    })
    assert requires_confirmation("my_delete_notifications", policy=ask_override)
    # Session allow overrides ask/balanced for relaxable tools only
    session_policy = ApprovalPolicy.from_mapping({
        "preset": "balanced",
        "session_allow": ["my_delete_notifications", "admin_delete_records"],
    })
    assert not requires_confirmation("my_delete_notifications", policy=session_policy)
    assert requires_confirmation("admin_delete_records", policy=session_policy)


def test_proposal_to_dict_marks_relaxable_vs_immutable_tools() -> None:
    relaxable_prop = ApprovalProposal(
        title="删除通知",
        proposal_id="prop_1",
        items=(
            ApprovalItem(
                call_id="c1",
                tool="my_delete_notifications",
                args={"ids": [1, 2]},
                summary="删除 2 条通知",
            ),
        ),
    ).to_dict()
    assert relaxable_prop["tools"] == ["my_delete_notifications"]
    assert relaxable_prop["relaxable_tools"] == ["my_delete_notifications"]
    assert relaxable_prop["all_relaxable"] is True

    mixed_prop = ApprovalProposal(
        title="批量操作",
        proposal_id="prop_2",
        items=(
            ApprovalItem(call_id="c1", tool="my_delete_notifications", args={}, summary="a"),
            ApprovalItem(call_id="c2", tool="admin_delete_records", args={}, summary="b"),
        ),
    ).to_dict()
    assert mixed_prop["relaxable_tools"] == ["my_delete_notifications"]
    assert mixed_prop["all_relaxable"] is False


class _BoundFakeModel(GenericFakeChatModel):
    def bind_tools(self, tools: Any, **kwargs: Any) -> _BoundFakeModel:
        return self


def test_single_compiled_graph_honors_per_run_approval_policy() -> None:
    asyncio.run(_run_single_compiled_graph_policy_scenarios())


async def _run_single_compiled_graph_policy_scenarios() -> None:
    executed: list[str] = []

    @tool("my_action")
    def my_action(action: str = "favorite") -> str:
        """Tier 1 personal action."""
        executed.append(f"my_action:{action}")
        return "ok"

    @tool("my_delete_notifications")
    def my_delete_notifications(ids: list[int]) -> str:
        """Relaxable Tier 2 personal cleanup."""
        executed.append(f"my_delete_notifications:{len(ids)}")
        return "deleted"

    @tool("admin_delete_records")
    def admin_delete_records(target: str) -> str:
        """Immutable Tier 2 safety floor."""
        executed.append(f"admin_delete_records:{target}")
        return "purged"

    reg = ToolRegistry([
        ToolSpec(
            my_action,
            frozenset({Role.ADMIN}),
            RiskTier.TIER_1_LOW_WRITE,
            AutonomyLevel.SILENT,
        ),
        ToolSpec(
            my_delete_notifications,
            frozenset({Role.ADMIN}),
            RiskTier.TIER_2_HIGH_WRITE,
            AutonomyLevel.PROPOSE,
        ),
        ToolSpec(
            admin_delete_records,
            frozenset({Role.ADMIN}),
            RiskTier.TIER_2_HIGH_WRITE,
            AutonomyLevel.NEVER,
        ),
    ])

    caller = CallerIdentity(uid=1, role=Role.ADMIN, conversation_id=1)

    # 1. Under `trust` preset, relaxable `my_delete_notifications` executes directly.
    model_trust = _BoundFakeModel(
        messages=iter([
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "id": "call_del_1",
                        "name": "my_delete_notifications",
                        "args": {"ids": [1, 2]},
                    }
                ],
            ),
            AIMessage(content="已清理完 2 条通知"),
        ])
    )
    graph = build_graph(
        model=model_trust,
        tools=reg.tools_for_role(Role.ADMIN),
        role=Role.ADMIN,
        checkpointer=MemorySaver(),
        registry=reg,
        enable_summarization=False,
    )
    ctx_trust = RunContext.from_caller(caller, approval_policy=ApprovalPolicy(preset="trust"))
    res_trust = await graph.ainvoke(
        {"messages": [HumanMessage(content="清掉通知")]},
        config={"configurable": {"thread_id": "t-trust"}},
        context=ctx_trust,
    )
    assert "__interrupt__" not in res_trust
    assert "my_delete_notifications:2" in executed

    # 2. Under `strict` preset, Tier 1 `my_action` DOES interrupt, and resumes cleanly.
    model_strict = _BoundFakeModel(
        messages=iter([
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "id": "call_act_1",
                        "name": "my_action",
                        "args": {"action": "favorite"},
                    }
                ],
            ),
            AIMessage(content="已收藏"),
        ])
    )
    graph_strict = build_graph(
        model=model_strict,
        tools=reg.tools_for_role(Role.ADMIN),
        role=Role.ADMIN,
        checkpointer=MemorySaver(),
        registry=reg,
        enable_summarization=False,
    )
    ctx_strict = RunContext.from_caller(caller, approval_policy=ApprovalPolicy(preset="strict"))
    res_strict = await graph_strict.ainvoke(
        {"messages": [HumanMessage(content="收藏这篇")]},
        config={"configurable": {"thread_id": "t-strict"}},
        context=ctx_strict,
    )
    assert "__interrupt__" in res_strict
    assert "my_action:favorite" not in executed
    res_strict_done = await graph_strict.ainvoke(
        build_hitl_resume_command("approve"),
        config={"configurable": {"thread_id": "t-strict"}},
        context=ctx_strict,
    )
    assert "__interrupt__" not in res_strict_done
    assert "my_action:favorite" in executed

    # 3. Even under `trust` + attempted `auto` + `session_allow`, immutable floor STILL interrupts.
    model_floor = _BoundFakeModel(
        messages=iter([
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "id": "call_floor_1",
                        "name": "admin_delete_records",
                        "args": {"target": "note:9"},
                    }
                ],
            ),
            AIMessage(content="已取消"),
        ])
    )
    graph_floor = build_graph(
        model=model_floor,
        tools=reg.tools_for_role(Role.ADMIN),
        role=Role.ADMIN,
        checkpointer=MemorySaver(),
        registry=reg,
        enable_summarization=False,
    )
    ctx_floor = RunContext.from_caller(
        caller,
        approval_policy=ApprovalPolicy.from_mapping({
            "preset": "trust",
            "overrides": {"admin_delete_records": "auto"},
            "session_allow": ["admin_delete_records"],
        }),
    )
    res_floor = await graph_floor.ainvoke(
        {"messages": [HumanMessage(content="删掉文章 9")]},
        config={"configurable": {"thread_id": "t-floor"}},
        context=ctx_floor,
    )
    assert "__interrupt__" in res_floor
    assert "admin_delete_records:note:9" not in executed
