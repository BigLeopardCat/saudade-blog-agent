#!/usr/bin/env python3
"""Online production trace quality scorer & Langfuse Scores exporter.

Reads `{trace_dir}/{YYYYMMDD}/v2-traces.jsonl`, scores recent turns across
deterministic reliability/efficiency/SLO/cache rubrics (plus optional
LLM-as-a-Judge semantic faithfulness on a bounded sample), tracks already-scored
`trace_id`s to stay idempotent on scheduled runs, and optionally pushes scores
to Langfuse via `agent.v2.observability.export_langfuse_score`.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import statistics
import sys
from collections import Counter
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from agent.v2.observability import export_langfuse_score  # noqa: E402

_SHANGHAI = ZoneInfo("Asia/Shanghai")
_JSON_OBJ_RE = re.compile(r"\{[\s\S]*\}")
_STATE_FILENAME = "online_scores_state.json"


@dataclass(frozen=True)
class TraceScoreRecord:
    trace_id: str
    started_at: str
    role: str
    status: str
    scores: dict[str, float]
    notes: list[str] = field(default_factory=list)


def load_recent_traces(trace_dir: Path, *, days: int = 7) -> list[dict[str, Any]]:
    """Load recent v2 JSONL traces across the last `days` calendar directories."""
    if not trace_dir.exists():
        return []
    today = datetime.now(_SHANGHAI).date()
    valid_dates = {
        (today - timedelta(days=offset)).strftime("%Y%m%d") for offset in range(max(1, days))
    }
    rows: list[dict[str, Any]] = []
    for day_dir in sorted(trace_dir.iterdir()):
        if not day_dir.is_dir() or day_dir.name not in valid_dates:
            continue
        jsonl = day_dir / "v2-traces.jsonl"
        if not jsonl.is_file():
            continue
        for raw_line in jsonl.read_text(encoding="utf-8", errors="replace").splitlines():
            line = raw_line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(obj, dict) and isinstance(obj.get("trace_id"), str):
                rows.append(obj)
    return rows


def load_scored_ids(state_path: Path) -> set[str]:
    if not state_path.is_file():
        return set()
    try:
        data = json.loads(state_path.read_text(encoding="utf-8"))
        ids = data.get("scored_trace_ids", []) if isinstance(data, dict) else []
        return {str(x) for x in ids if isinstance(x, str)}
    except (OSError, json.JSONDecodeError):
        return set()


def save_scored_ids(state_path: Path, scored_ids: set[str], *, max_keep: int = 5_000) -> None:
    trimmed = sorted(scored_ids)[-max_keep:]
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(
        json.dumps({"scored_trace_ids": trimmed}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def _latency_slo_score(duration_ms: int) -> float:
    if duration_ms <= 8_000:
        return 1.0
    if duration_ms <= 12_000:
        return 0.7
    if duration_ms <= 20_000:
        return 0.3
    return 0.0


def score_trace_deterministic(trace: dict[str, Any]) -> TraceScoreRecord:
    """Compute deterministic online reliability, tool efficiency, SLO, and cache scores."""
    trace_id = str(trace.get("trace_id") or "")
    status = str(trace.get("status") or "ok")
    error = trace.get("error")
    notes: list[str] = []

    if status == "ok" and not error:
        reliability = 1.0
    elif status in {"interrupted", "cancelled"} and not error:
        reliability = 0.5
    else:
        reliability = 0.0
        notes.append(f"error={str(error or status)[:80]}")

    raw_tools = trace.get("tool_calls")
    tool_calls = raw_tools if isinstance(raw_tools, list) else []
    tool_errors = sum(
        1
        for tc in tool_calls
        if isinstance(tc, dict)
        and (tc.get("ok") is False or tc.get("status") in {"error", "rejected"})
    )
    tool_names = Counter(
        str(tc.get("name") or "")
        for tc in tool_calls
        if isinstance(tc, dict) and tc.get("name")
    )
    excess_repeats = sum(max(0, cnt - 2) for cnt in tool_names.values())
    rounds = int(trace.get("rounds") or 1)
    extra_rounds = max(0, rounds - 3)
    tool_eff = max(
        0.0,
        round(1.0 - 0.25 * tool_errors - 0.15 * extra_rounds - 0.10 * excess_repeats, 4),
    )
    if tool_errors:
        notes.append(f"tool_errors={tool_errors}")
    if excess_repeats:
        repeated_desc = ",".join(
            f"{nm}x{cnt}" for nm, cnt in tool_names.items() if cnt >= 3
        )
        notes.append(f"repeat_tools={repeated_desc}")

    duration_ms = int(trace.get("duration_ms") or trace.get("total_ms") or 0)
    latency_score = _latency_slo_score(duration_ms)

    scores: dict[str, float] = {
        "online_reliability": reliability,
        "online_tool_efficiency": tool_eff,
        "online_latency_slo": latency_score,
    }
    inp = int(trace.get("input_tokens") or 0)
    cached = int(trace.get("cache_read_tokens") or 0)
    if inp > 0:
        scores["online_cache_efficiency"] = round(min(1.0, max(0.0, cached / inp)), 4)

    return TraceScoreRecord(
        trace_id=trace_id,
        started_at=str(trace.get("started_at") or ""),
        role=str(trace.get("role") or "visitor"),
        status=status,
        scores=scores,
        notes=notes,
    )


def _parse_judge_json(raw_text: str) -> tuple[float, float, str] | None:
    match = _JSON_OBJ_RE.search(raw_text)
    if not match:
        return None
    try:
        obj = json.loads(match.group(0))
    except json.JSONDecodeError:
        return None
    if not isinstance(obj, dict):
        return None
    faith = obj.get("faithfulness")
    helpful = obj.get("helpfulness")
    if not isinstance(faith, int | float) or not isinstance(helpful, int | float):
        return None
    return (
        round(min(1.0, max(0.0, float(faith))), 4),
        round(min(1.0, max(0.0, float(helpful))), 4),
        str(obj.get("rationale") or "").strip()[:120],
    )


async def _default_llm_judge(trace: dict[str, Any]) -> tuple[float, float, str] | None:
    from langchain_core.messages import HumanMessage

    from models.llm import get_llm

    prompt = (
        "你是严格的 AI Agent 线上质量评审员。请仅返回一段 JSON，格式：\n"
        '{"faithfulness": 0.0-1.0, "helpfulness": 0.0-1.0, "rationale": "一句简评"}\n'
        f"用户消息摘要：{str(trace.get('message_preview') or '')[:200]}\n"
        f"回复摘要：{str(trace.get('reply_preview') or '')[:260]}\n"
        f"执行状态：{trace.get('status')}，轮次：{trace.get('rounds')}，"
        f"工具数：{len(trace.get('tool_calls') or [])}"
    )
    llm = get_llm()
    resp = await llm.ainvoke([HumanMessage(content=prompt)])
    text = resp.content if isinstance(resp.content, str) else str(resp.content)
    return _parse_judge_json(text)


JudgeFn = Callable[[dict[str, Any]], Awaitable[tuple[float, float, str] | None]]
ExporterFn = Callable[..., Awaitable[bool]]


async def score_traces_async(
    traces: Sequence[dict[str, Any]],
    *,
    already_scored: set[str] | None = None,
    llm_judge: bool = False,
    judge_limit: int = 5,
    judge_fn: JudgeFn | None = None,
    push_langfuse: bool = False,
    exporter: ExporterFn = export_langfuse_score,
    base_dir: Path | None = None,
) -> tuple[list[TraceScoreRecord], int]:
    """Score pending traces and optionally export scores to Langfuse."""
    seen = already_scored or set()
    results: list[TraceScoreRecord] = []
    judged = 0
    exported_count = 0
    active_judge = judge_fn or _default_llm_judge

    for trace in traces:
        tid = str(trace.get("trace_id") or "").strip()
        if not tid or tid in seen:
            continue
        rec = score_trace_deterministic(trace)
        if llm_judge and judged < max(0, judge_limit) and trace.get("reply_preview"):
            judged += 1
            try:
                verdict = await active_judge(trace)
            except Exception:  # noqa: BLE001
                verdict = None
            if verdict is not None:
                faith, helpful, rationale = verdict
                rec.scores["online_semantic_faithfulness"] = faith
                rec.scores["online_helpfulness"] = helpful
                if rationale:
                    rec.notes.append(rationale)
        results.append(rec)
        if push_langfuse:
            comment = "; ".join(rec.notes)
            for metric_name, val in rec.scores.items():
                ok = await exporter(
                    tid,
                    metric_name,
                    val,
                    comment=comment,
                    source="online_eval",
                    base_dir=base_dir,
                )
                if ok:
                    exported_count += 1
    return results, exported_count


def summarize_scores(records: Sequence[TraceScoreRecord]) -> dict[str, Any]:
    buckets: dict[str, list[float]] = {}
    for rec in records:
        for k, v in rec.scores.items():
            buckets.setdefault(k, []).append(v)
    return {
        "scored_traces": len(records),
        "metrics": {
            k: {
                "count": len(vals),
                "mean": round(statistics.fmean(vals), 4),
                "min": round(min(vals), 4),
            }
            for k, vals in sorted(buckets.items())
        },
    }


def render_online_eval_markdown(summary: dict[str, Any], *, exported: int) -> str:
    lines = [
        "# Saudade Agent 线上质量打分报告（Online Eval）",
        "",
        f"- 本次评估 Trace 数：{summary['scored_traces']}",
        f"- 推送至 Langfuse Scores 数：{exported}",
        "",
        "| 指标 | 样本数 | 均值 | 最低分 |",
        "|---|---:|---:|---:|",
    ]
    for name, stats in summary["metrics"].items():
        lines.append(
            f"| `{name}` | {stats['count']} | {stats['mean']:.4f} | {stats['min']:.4f} |"
        )
    lines.append("")
    return "\n".join(lines)


def _resolve_default_trace_dir() -> Path:
    from config.settings import settings

    return Path(settings.trace_dir)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Score recent production traces for Langfuse.")
    parser.add_argument("--trace-dir", type=Path, default=None)
    parser.add_argument("--days", type=int, default=7)
    parser.add_argument("--force", action="store_true", help="Re-score already scored traces.")
    parser.add_argument("--llm-judge", action="store_true", help="Run sampled LLM-as-a-Judge.")
    parser.add_argument("--judge-limit", type=int, default=5)
    parser.add_argument("--push-langfuse", action="store_true")
    parser.add_argument("--report-json", type=Path, default=None)
    parser.add_argument("--report-md", type=Path, default=None)
    args = parser.parse_args(list(argv) if argv is not None else None)

    trace_dir = args.trace_dir or _resolve_default_trace_dir()
    state_path = trace_dir / _STATE_FILENAME
    scored_ids = set() if args.force else load_scored_ids(state_path)
    traces = load_recent_traces(trace_dir, days=args.days)

    records, exported = asyncio.run(
        score_traces_async(
            traces,
            already_scored=scored_ids,
            llm_judge=args.llm_judge,
            judge_limit=args.judge_limit,
            push_langfuse=args.push_langfuse,
            base_dir=trace_dir,
        )
    )
    if records and not args.force:
        save_scored_ids(state_path, scored_ids | {r.trace_id for r in records})

    summary = summarize_scores(records)
    payload = {
        "trace_dir": str(trace_dir),
        "days": args.days,
        "exported_to_langfuse": exported,
        "summary": summary,
        "records": [asdict(r) for r in records],
    }
    if args.report_json:
        args.report_json.parent.mkdir(parents=True, exist_ok=True)
        args.report_json.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    if args.report_md:
        args.report_md.parent.mkdir(parents=True, exist_ok=True)
        args.report_md.write_text(
            render_online_eval_markdown(summary, exported=exported), encoding="utf-8"
        )
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
