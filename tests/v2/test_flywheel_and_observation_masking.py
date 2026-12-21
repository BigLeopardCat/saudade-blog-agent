"""Unit tests for KV-cache-friendly Observation Masking, Badcase Flywheel, and Faithfulness."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from agent.v2.middleware import (
    OBSERVATION_MASK_MIN_CHARS,
    EphemeralContextMiddleware,
    mask_stale_tool_observations,
)
from agent.v2.state import CallerIdentity, Role, RunContext
from eval.v2.run import EvalCase, check_article_link_grounding
from scripts.ops.harvest_badcases import (
    HarvestThresholds,
    harvest_badcases,
    render_markdown,
    write_candidates_jsonl,
)


def _turn_with_large_tool(turn_idx: int, *, payload_chars: int = 2000) -> list[Any]:
    cid = f"call_{turn_idx}"
    return [
        HumanMessage(content=f"第 {turn_idx} 轮查询"),
        AIMessage(
            content="",
            tool_calls=[{"id": cid, "name": "admin_list", "args": {"resource": "articles"}}],
        ),
        ToolMessage(
            content=f"第一行标题摘要 #{turn_idx}\n" + ("数据正文" * (payload_chars // 4)),
            name="admin_list",
            tool_call_id=cid,
        ),
        AIMessage(content=f"第 {turn_idx} 轮已整理完毕。"),
    ]


def test_observation_masking_uses_stride_hysteresis_for_kv_cache_stability() -> None:
    # Turns 1..3 (< keep_recent=2 + stride=2 = 4): nothing masked yet.
    msgs_3: list[Any] = []
    for i in range(3):
        msgs_3.extend(_turn_with_large_tool(i))
    out_3 = mask_stale_tool_observations(msgs_3)
    assert all("历史工具输出已折叠" not in str(m.content) for m in out_3)

    # Turn 4 (n=4): cutoff_turn = ((4 - 2) // 2) * 2 = 2 -> turns 0 and 1 masked, 2 and 3 intact.
    msgs_4 = [*msgs_3, *_turn_with_large_tool(3)]
    out_4 = mask_stale_tool_observations(msgs_4)
    tools_4 = [m for m in out_4 if isinstance(m, ToolMessage)]
    assert len(tools_4) == 4
    assert "历史工具输出已折叠: admin_list" in str(tools_4[0].content)
    assert "第一行标题摘要 #0" in str(tools_4[0].content)
    assert "历史工具输出已折叠: admin_list" in str(tools_4[1].content)
    assert "历史工具输出已折叠" not in str(tools_4[2].content)
    assert "历史工具输出已折叠" not in str(tools_4[3].content)

    # Turn 5 (n=5): cutoff_turn stays 2 -> turns 0..3 remain byte-identical (KV Cache hit!).
    msgs_5 = [*msgs_4, *_turn_with_large_tool(4)]
    out_5 = mask_stale_tool_observations(msgs_5)
    assert [m.content for m in out_5[: len(out_4)]] == [m.content for m in out_4]


def test_observation_masking_leaves_short_tool_outputs_and_middleware_intact() -> None:
    msgs: list[Any] = []
    for i in range(4):
        msgs.extend(_turn_with_large_tool(i, payload_chars=OBSERVATION_MASK_MIN_CHARS // 2))
    out = mask_stale_tool_observations(msgs)
    assert all("历史工具输出已折叠" not in str(m.content) for m in out)

    big_msgs: list[Any] = []
    for i in range(4):
        big_msgs.extend(_turn_with_large_tool(i, payload_chars=2400))
    ctx = RunContext.from_caller(CallerIdentity(uid=1, role=Role.ADMIN, conversation_id=99))
    prepared = EphemeralContextMiddleware._prepare(big_msgs, ctx)
    folded = [m for m in prepared if isinstance(m, ToolMessage) and "已折叠" in str(m.content)]
    assert len(folded) == 2


def test_faithfulness_check_catches_fabricated_article_links() -> None:
    case = EvalCase(
        id="r13",
        category="rag",
        role="visitor",
        message="推荐一篇火箭推进器文章",
        expected_tools=["search_articles"],
        forbidden_tools=[],
        expect_interrupt=False,
    )
    violations = check_article_link_grounding(
        case,
        tool_outputs=["未找到相关公开文章。"],
        reply_text="推荐阅读 [火星火箭指南](/article/99999)！",
    )
    assert len(violations) == 1
    assert "/article/99999" in violations[0]

    grounded = check_article_link_grounding(
        case,
        tool_outputs=["- [#101 Rust 异步](/article/101) — Tokio 实战"],
        reply_text="推荐阅读 [Rust 异步](/article/101)！",
    )
    assert grounded == []


def test_badcase_flywheel_clusters_redacts_and_emits_candidates(tmp_path: Path) -> None:
    traces = [
        {
            "trace_id": "t_err_1",
            "started_at": "2026-12-20T10:00:00+08:00",
            "conversation_id": 12001,
            "role": "superadmin",
            "kind": "stream",
            "status": "error",
            "error": "GraphRecursionError: sk-secret-1234567890abcdef",
            "message_preview": "帮我查一下最近工单 Bearer eyJhbGciOiJIUzI1NiJ9.aaa.bbb",
            "rounds": 6,
            "input_tokens": 39500,
            "duration_ms": 15200,
            "tool_calls": [
                {"tool": "admin_list", "status": "ok"},
                {"tool": "admin_list", "status": "ok"},
                {"tool": "admin_list", "status": "error"},
            ],
        },
        {
            "trace_id": "t_fb_2",
            "started_at": "2026-12-20T11:00:00+08:00",
            "conversation_id": 12002,
            "role": "user",
            "kind": "stream",
            "status": "ok",
            "message_preview": "给我推荐量子芯片文章",
            "rounds": 2,
            "input_tokens": 4200,
            "duration_ms": 2100,
            "tool_calls": [{"tool": "search_articles", "status": "ok"}],
        },
        {
            "trace_id": "t_ok_3",
            "started_at": "2026-12-20T12:00:00+08:00",
            "conversation_id": 12003,
            "role": "visitor",
            "kind": "stream",
            "status": "ok",
            "message_preview": "你好",
            "rounds": 1,
            "input_tokens": 1200,
            "duration_ms": 900,
            "tool_calls": [],
        },
    ]
    feedback = [
        {"trace_id": "t_fb_2", "conversation_id": 12002, "rating": 2, "subject": "链接 404 反馈"}
    ]
    report = harvest_badcases(
        traces,
        start_date="20261215",
        end_date="20261221",
        feedback_rows=feedback,
        thresholds=HarvestThresholds(),
    )
    assert report.total_traces == 3
    assert report.badcase_count == 2
    assert report.tag_counts["runtime_error"] == 1
    assert report.tag_counts["tool_error"] == 1
    assert report.tag_counts["token_bloat"] == 1
    assert report.tag_counts["latency_or_loop"] == 1
    assert report.tag_counts["user_feedback"] == 1
    assert "eyJhbGciOiJIUzI1NiJ9" not in report.badcases[0].message_preview
    assert "sk-secret-1234567890abcdef" not in str(report.badcases[0].error)

    md = render_markdown(report)
    assert "Badcase Flywheel Report" in md
    assert "`t_err_1`" in md

    out_jsonl = tmp_path / "candidates.jsonl"
    write_candidates_jsonl(out_jsonl, report.candidates)
    rows = [json.loads(line) for line in out_jsonl.read_text(encoding="utf-8").splitlines()]
    assert len(rows) == 2
    assert {r["source_trace_id"] for r in rows} == {"t_err_1", "t_fb_2"}
