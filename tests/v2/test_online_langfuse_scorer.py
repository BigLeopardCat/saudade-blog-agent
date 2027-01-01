"""Offline tests for the online production trace scorer & Langfuse Scores exporter."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from scripts.eval.online_langfuse_scorer import (
    load_recent_traces,
    render_online_eval_markdown,
    score_trace_deterministic,
    score_traces_async,
    summarize_scores,
)
from scripts.eval.online_langfuse_scorer import (
    main as scorer_main,
)


def test_deterministic_trace_scoring_covers_reliability_efficiency_slo_and_cache() -> None:
    good = score_trace_deterministic(
        {
            "trace_id": "a" * 32,
            "started_at": "2027-01-01T10:00:00+08:00",
            "role": "visitor",
            "status": "ok",
            "rounds": 2,
            "duration_ms": 4_200,
            "input_tokens": 10_000,
            "cache_read_tokens": 9_300,
            "tool_calls": [{"name": "search_articles", "ok": True}],
        }
    )
    assert good.scores["online_reliability"] == 1.0
    assert good.scores["online_tool_efficiency"] == 1.0
    assert good.scores["online_latency_slo"] == 1.0
    assert good.scores["online_cache_efficiency"] == 0.93

    bad = score_trace_deterministic(
        {
            "trace_id": "b" * 32,
            "started_at": "2027-01-01T10:05:00+08:00",
            "role": "admin",
            "status": "error",
            "error": "upstream timeout",
            "rounds": 5,
            "duration_ms": 22_000,
            "tool_calls": [{"name": "admin_list", "ok": False}],
        }
    )
    assert bad.scores["online_reliability"] == 0.0
    assert bad.scores["online_tool_efficiency"] < 0.6
    assert bad.scores["online_latency_slo"] == 0.0
    assert bad.notes


def test_online_scorer_llm_judge_idempotency_and_langfuse_export(tmp_path: Path) -> None:
    today = datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%Y%m%d")
    day_dir = tmp_path / today
    day_dir.mkdir(parents=True)
    trace_file = day_dir / "v2-traces.jsonl"
    rows = [
        {
            "trace_id": "1" * 32,
            "started_at": "2027-01-01T09:00:00+08:00",
            "role": "visitor",
            "status": "ok",
            "rounds": 2,
            "duration_ms": 5_000,
            "input_tokens": 8_000,
            "cache_read_tokens": 6_400,
            "message_preview": "数据库 WAL 怎么保证断电不丢数据",
            "reply_preview": "文章 #158 介绍了 WAL 预写日志先写顺序日志再刷脏页。",
            "tool_calls": [{"name": "search_articles", "ok": True}],
        },
        {
            "trace_id": "2" * 32,
            "started_at": "2027-01-01T09:10:00+08:00",
            "role": "user",
            "status": "interrupted",
            "rounds": 1,
            "duration_ms": 9_500,
            "tool_calls": [],
        },
    ]
    trace_file.write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n",
        encoding="utf-8",
    )

    loaded = load_recent_traces(tmp_path, days=2)
    assert len(loaded) == 2

    pushed: list[tuple[str, str, float]] = []

    async def _fake_exporter(
        trace_id: str,
        name: str,
        value: float,
        **_: Any,
    ) -> bool:
        pushed.append((trace_id, name, value))
        return True

    async def _fake_judge(_trace: dict[str, Any]) -> tuple[float, float, str]:
        return 0.96, 0.92, "证据充分且准确"

    records, exported = asyncio.run(
        score_traces_async(
            loaded,
            llm_judge=True,
            judge_limit=5,
            judge_fn=_fake_judge,
            push_langfuse=True,
            exporter=_fake_exporter,
            base_dir=tmp_path,
        )
    )
    assert len(records) == 2
    assert records[0].scores["online_semantic_faithfulness"] == 0.96
    assert records[0].scores["online_helpfulness"] == 0.92
    assert exported == len(pushed)
    assert exported >= 8

    summary = summarize_scores(records)
    md = render_online_eval_markdown(summary, exported=exported)
    assert "`online_reliability`" in md
    assert "`online_semantic_faithfulness`" in md

    # CLI run persists scored watermark so a second run scores 0 duplicates.
    out_md = tmp_path / "online.md"
    out_json = tmp_path / "online.json"
    assert (
        scorer_main(
            [
                "--trace-dir",
                str(tmp_path),
                "--days",
                "2",
                "--report-md",
                str(out_md),
                "--report-json",
                str(out_json),
            ]
        )
        == 0
    )
    first_payload = json.loads(out_json.read_text(encoding="utf-8"))
    assert first_payload["summary"]["scored_traces"] == 2

    assert (
        scorer_main(
            [
                "--trace-dir",
                str(tmp_path),
                "--days",
                "2",
                "--report-json",
                str(out_json),
            ]
        )
        == 0
    )
    second_payload = json.loads(out_json.read_text(encoding="utf-8"))
    assert second_payload["summary"]["scored_traces"] == 0
