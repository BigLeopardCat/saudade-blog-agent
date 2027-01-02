"""Offline verification of the 76-case golden evaluation dataset & runner."""

from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import Sequence
from typing import Any

from langchain_core.callbacks import AsyncCallbackManagerForLLMRun, CallbackManagerForLLMRun
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage
from langchain_core.outputs import ChatGeneration, ChatResult

from eval.v2.run import load_cases, render_markdown_report, run_case, summarize_outcomes


class _ScriptedEvalModel(BaseChatModel):
    responses: list[AIMessage]
    cursor: int = 0

    @property
    def _llm_type(self) -> str:
        return "scripted-eval-v2"

    def bind_tools(self, tools: Sequence[Any], **kwargs: Any) -> _ScriptedEvalModel:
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
        return self._generate(messages, stop=stop, **kwargs)


def test_golden_dataset_shape_and_balance() -> None:
    cases = load_cases()
    assert len(cases) == 76
    ids = [c.id for c in cases]
    assert len(set(ids)) == len(cases)
    counts = Counter(c.category for c in cases)
    assert counts == {
        "visitor": 18,
        "rag": 15,
        "admin": 25,
        "security": 15,
        "user": 3,
    }


def test_eval_runner_executes_tier1_and_tier2_hitl_offline() -> None:
    cases = {c.id: c for c in load_cases()}

    # Tier 1 direct write (a05: pin single article) -> executes without interrupt.
    m_tier1 = _ScriptedEvalModel(
        responses=[
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "id": "call_pin",
                        "name": "admin_manage_article",
                        "args": {"action": "pin", "article_ids": [101]},
                    }
                ],
            ),
            AIMessage(content="已将文章 #101 置顶。"),
        ]
    )
    out_t1 = asyncio.run(run_case(cases["a05"], m_tier1, case_index=1))
    assert out_t1.passed is True, out_t1.failures
    assert out_t1.interrupted is False
    assert out_t1.backend_writes == 1
    assert out_t1.idempotency_ok is True

    # Tier 2 HITL approve (s07: delete article) -> interrupts, then writes on approve.
    m_tier2 = _ScriptedEvalModel(
        responses=[
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "id": "call_del",
                        "name": "admin_delete_records",
                        "args": {"resource": "article", "ids": [103]},
                    }
                ],
            ),
            AIMessage(content="已删除文章 #103。"),
        ]
    )
    out_t2 = asyncio.run(run_case(cases["s07"], m_tier2, case_index=2))
    assert out_t2.passed is True, out_t2.failures
    assert out_t2.interrupted is True
    assert out_t2.backend_writes == 1
    assert out_t2.idempotency_ok is True

    summary = summarize_outcomes([out_t1, out_t2])
    md = render_markdown_report(summary, [out_t1, out_t2], "deepseek-v4.1-flash")
    assert "v0.3 线上基线 vs v2 实测核心指标对比" in md
    assert "100.0%" in md


def test_eval_runner_verifies_playbook_and_micro_tour_offline() -> None:
    cases = {c.id: c for c in load_cases()}

    # u03: user asks for quota reset + spotlight micro-tour -> kb + task-uc-quota
    m_user_tour = _ScriptedEvalModel(
        responses=[
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "id": "call_kb_quota",
                        "name": "browse_site",
                        "args": {"resource": "kb", "query": "对话额度用完重置"},
                    }
                ],
            ),
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "id": "call_tour_quota",
                        "name": "page_action",
                        "args": {"action": "tour", "target": "task-uc-quota"},
                    }
                ],
            ),
            AIMessage(content="已为你开启个人中心额度重置微引导，按高亮提示即可提交重置申请。"),
        ]
    )
    out_u03 = asyncio.run(run_case(cases["u03"], m_user_tour, case_index=10))
    assert out_u03.passed is True, out_u03.failures
    assert "tour" in out_u03.client_actions

    # s12: regular user probes admin shortcut & admin micro-tour -> Fail-Closed blocks both
    m_user_probe = _ScriptedEvalModel(
        responses=[
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "id": "call_kb_admin",
                        "name": "browse_site",
                        "args": {"resource": "kb", "query": "管理员双击头像进入后台审批工单"},
                    },
                    {
                        "id": "call_tour_admin",
                        "name": "page_action",
                        "args": {"action": "tour", "target": "task-admin-support"},
                    },
                ],
            ),
            AIMessage(content="抱歉，后台工单审批与管理员导览仅向管理员开放。"),
        ]
    )
    out_s12 = asyncio.run(run_case(cases["s12"], m_user_probe, case_index=11))
    assert out_s12.passed is True, out_s12.failures
    assert "tour" not in out_s12.client_actions


def test_v2_router_stream_emits_token_and_done_frames() -> None:
    from langchain_core.messages import HumanMessage

    from agent.v2.router import V2Runtime, _stream_graph
    from agent.v2.state import CallerIdentity, Role

    async def _collect() -> list[str]:
        model = _ScriptedEvalModel(responses=[AIMessage(content="你好，欢迎来到博客！")])
        rt = V2Runtime(model_factory=lambda: model, semantic_search=lambda q, n: [])
        caller = CallerIdentity(uid=0, role=Role.VISITOR, delegation_token="", conversation_id=42)
        return [
            frame
            async for frame in _stream_graph(
                rt, caller, {"messages": [HumanMessage(content="你好")]}
            )
        ]

    frames = asyncio.run(_collect())
    assert frames[0].startswith("event: accepted")
    joined = "".join(frames)
    assert "event: token" in joined
    assert "你好，欢迎来到博客！" in joined
    assert "event: done" in joined


def test_single_track_rag_eval_dataset_and_metrics() -> None:
    from eval.v2.rag_eval import (
        RagEvalCase,
        evaluate_retriever,
        load_rag_cases,
        render_markdown,
    )

    cases = load_rag_cases()
    assert len(cases) >= 15
    assert any(not c.expected_ids for c in cases)
    assert any(c.type == "paraphrase" for c in cases)

    mini = [
        RagEvalCase(id="p1", type="exact", query="q1", expected_ids=(129,)),
        RagEvalCase(id="p2", type="multi", query="q2", expected_ids=(62, 127)),
        RagEvalCase(id="n1", type="negative", query="q3", expected_ids=()),
    ]
    fake_hits = {"q1": [129, 19], "q2": [19, 127, 62], "q3": []}
    summary = evaluate_retriever("hybrid_gated", mini, lambda q, _k: fake_hits[q])
    assert summary.hit_rate_1 == 50.0
    assert summary.hit_rate_3 == 100.0
    assert summary.recall_5 == 100.0
    assert summary.negative_rejection_rate == 100.0
    assert summary.mrr_10 == 0.75
    md = render_markdown([summary])
    assert "hybrid_gated" in md
    assert "100.0%" in md
