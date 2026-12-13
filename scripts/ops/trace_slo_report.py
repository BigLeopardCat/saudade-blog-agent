#!/usr/bin/env python3
"""Lightweight zero-dependency SLO digest CLI for Saudade Agent v2 JSONL traces.

Reads `{TRACE_DIR}/{YYYYMMDD}/v2-traces.jsonl`, computes reliability, latency,
KV prompt cache, tool execution, HITL, and token/cost metrics, and optionally
checks them against the production SLO thresholds.
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
from collections import Counter
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

_SHANGHAI = ZoneInfo("Asia/Shanghai")
_DEFAULT_TRACE_DIR = "/var/lib/saudade-agent/traces"
_TRACE_FILENAME = "v2-traces.jsonl"


@dataclass(frozen=True)
class SloThresholds:
    """Target SLO gates tailored for saudade.site personal blog deployment."""

    min_non_error_rate: float = 0.99
    max_ttft_p50_ms: float = 2500.0
    max_ttft_p95_ms: float = 5000.0
    max_first_event_p50_ms: float = 3000.0
    max_first_event_p95_ms: float = 5500.0
    max_duration_p50_ms: float = 6000.0
    max_duration_p95_ms: float = 12000.0
    max_rounds_mean: float = 2.2
    max_rounds_p95: float = 4.0
    min_tool_success_rate: float = 0.98
    min_cache_hit_rate: float = 0.60
    max_input_tokens_p95: float = 25000.0


@dataclass(frozen=True)
class SloCheckResult:
    """Evaluation outcome for a single SLO gate."""

    name: str
    target: str
    actual: str
    status: str  # "pass" | "fail" | "na"


def percentile(values: Sequence[float], q: float) -> float | None:
    """Return continuous linear-interpolated percentile in `[0, 1]`, or None if empty."""
    if not values:
        return None
    ordered = sorted(float(v) for v in values)
    pos = (len(ordered) - 1) * q
    lo = int(pos)
    hi = min(lo + 1, len(ordered) - 1)
    frac = pos - lo
    return ordered[lo] + (ordered[hi] - ordered[lo]) * frac


def resolve_dates(end_day: str | None, days: int) -> list[str]:
    """Build sorted list of `YYYYMMDD` date directories ending at `end_day`."""
    if days < 1:
        raise ValueError("--days must be >= 1")
    anchor = (
        datetime.strptime(end_day, "%Y%m%d").date()
        if end_day
        else datetime.now(_SHANGHAI).date()
    )
    return [
        (anchor - timedelta(days=offset)).strftime("%Y%m%d")
        for offset in range(days - 1, -1, -1)
    ]


def _matches_filters(
    row: dict[str, Any],
    *,
    role: str | None,
    model: str | None,
) -> bool:
    if role and str(row.get("role") or "") != role:
        return False
    return not (model and str(row.get("model") or "") != model)


def load_traces(
    trace_dir: Path,
    dates: Sequence[str],
    *,
    role: str | None = None,
    model: str | None = None,
) -> tuple[list[dict[str, Any]], int, list[str]]:
    """Load matching v2 JSONL records; return `(records, malformed_lines, files_read)`."""
    records: list[dict[str, Any]] = []
    malformed = 0
    files_read: list[str] = []
    for day in dates:
        path = trace_dir / day / _TRACE_FILENAME
        if not path.is_file():
            continue
        files_read.append(str(path))
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            for raw in fh:
                line = raw.strip()
                if not line:
                    continue
                try:
                    parsed = json.loads(line)
                except json.JSONDecodeError:
                    malformed += 1
                    continue
                if not isinstance(parsed, dict):
                    malformed += 1
                    continue
                if _matches_filters(parsed, role=role, model=model):
                    records.append(parsed)
    return records, malformed, files_read


def _num(value: Any) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    return None


def _resolve_hitl_decision(row: dict[str, Any]) -> str | None:
    explicit = row.get("hitl_decision")
    if explicit in ("approve", "reject"):
        return str(explicit)
    if row.get("kind") != "approval":
        return None
    preview = str(row.get("message_preview") or "").strip().lower()
    if preview == "decision=approve":
        return "approve"
    if preview == "decision=reject":
        return "reject"
    return None


def _latency_stats(values: Sequence[float]) -> dict[str, Any]:
    if not values:
        return {"count": 0, "mean": None, "p50": None, "p90": None, "p95": None, "max": None}
    p50 = percentile(values, 0.50)
    p90 = percentile(values, 0.90)
    p95 = percentile(values, 0.95)
    return {
        "count": len(values),
        "mean": round(statistics.mean(values), 1),
        "p50": round(p50, 1) if p50 is not None else None,
        "p90": round(p90, 1) if p90 is not None else None,
        "p95": round(p95, 1) if p95 is not None else None,
        "max": round(max(values), 1),
    }


def _collect_tool_metrics(records: Sequence[dict[str, Any]]) -> dict[str, Any]:
    executed = 0
    succeeded = 0
    failed = 0
    pending = 0
    rejected = 0
    totals: Counter[str] = Counter()
    failures: Counter[str] = Counter()

    for row in records:
        calls = row.get("tool_calls")
        if not isinstance(calls, list):
            continue
        for call in calls:
            if not isinstance(call, dict):
                continue
            name = str(call.get("name") or "<unknown>")
            status = str(call.get("status") or "")
            if status == "pending":
                pending += 1
            elif status == "rejected":
                rejected += 1
            elif status == "error":
                executed += 1
                failed += 1
                totals[name] += 1
                failures[name] += 1
            else:
                executed += 1
                succeeded += 1
                totals[name] += 1

    top_failed = [
        {
            "tool": name,
            "failed": count,
            "executed": totals[name],
            "fail_rate": round(count / totals[name], 4) if totals[name] else 0.0,
        }
        for name, count in failures.most_common(5)
    ]
    top_tools = [{"tool": name, "executed": count} for name, count in totals.most_common(8)]
    return {
        "executed": executed,
        "succeeded": succeeded,
        "failed": failed,
        "pending": pending,
        "rejected": rejected,
        "success_rate": round(succeeded / executed, 4) if executed else None,
        "top_failed": top_failed,
        "top_tools": top_tools,
    }


def _collect_hitl_metrics(records: Sequence[dict[str, Any]]) -> dict[str, Any]:
    triggered = 0
    approved = 0
    rejected = 0
    proposed_tools: Counter[str] = Counter()

    for row in records:
        hitl_tools = row.get("hitl_tools")
        has_tools = isinstance(hitl_tools, list) and len(hitl_tools) > 0
        if row.get("status") == "interrupted" or has_tools:
            triggered += 1
        if isinstance(hitl_tools, list):
            for name in hitl_tools:
                if name:
                    proposed_tools[str(name)] += 1
        decision = _resolve_hitl_decision(row)
        if decision == "approve":
            approved += 1
        elif decision == "reject":
            rejected += 1

    decided = approved + rejected
    return {
        "triggered_turns": triggered,
        "approved": approved,
        "rejected": rejected,
        "approval_rate": round(approved / decided, 4) if decided else None,
        "proposed_tools": dict(proposed_tools.most_common(10)),
    }


def _collect_token_and_cost_metrics(records: Sequence[dict[str, Any]]) -> dict[str, Any]:
    total_in = 0
    total_out = 0
    total_cache = 0
    multi_in = 0
    multi_cache = 0
    input_series: list[float] = []
    output_series: list[float] = []
    seen_threads: set[str] = set()
    cost_sum = 0.0
    cost_turns = 0
    list_cost_sum = 0.0
    list_cost_turns = 0
    billing_sources: Counter[str] = Counter()

    for row in records:
        inp = int(_num(row.get("input_tokens")) or 0)
        out = int(_num(row.get("output_tokens")) or 0)
        cached = int(_num(row.get("cache_read_tokens")) or 0)
        rounds = int(_num(row.get("rounds")) or 0)
        thread_id = str(row.get("thread_id") or "")
        is_followup = bool(thread_id and thread_id in seen_threads)
        if thread_id:
            seen_threads.add(thread_id)

        if inp > 0:
            total_in += inp
            total_cache += cached
            input_series.append(float(inp))
            if is_followup or rounds >= 2:
                multi_in += inp
                multi_cache += cached
        if out > 0:
            total_out += out
            output_series.append(float(out))

        src = row.get("provider_billing_source")
        if isinstance(src, str) and src:
            billing_sources[src] += 1
        cost = _num(row.get("provider_cost_usd"))
        if cost is not None:
            cost_sum += cost
            cost_turns += 1
        list_cost = _num(row.get("provider_list_cost_usd"))
        if list_cost is not None:
            list_cost_sum += list_cost
            list_cost_turns += 1

    p95_in = percentile(input_series, 0.95)
    return {
        "total_input_tokens": total_in,
        "total_output_tokens": total_out,
        "total_cache_read_tokens": total_cache,
        "avg_input_tokens": round(statistics.mean(input_series), 1) if input_series else None,
        "p95_input_tokens": round(p95_in, 1) if p95_in is not None else None,
        "avg_output_tokens": round(statistics.mean(output_series), 1) if output_series else None,
        "cache_hit_rate": round(total_cache / total_in, 4) if total_in else None,
        "multi_turn_cache_hit_rate": round(multi_cache / multi_in, 4) if multi_in else None,
        "billing_sources": dict(billing_sources),
        "provider_cost_usd_total": round(cost_sum, 6) if cost_turns else None,
        "provider_list_cost_usd_total": round(list_cost_sum, 6) if list_cost_turns else None,
        "avg_list_cost_usd_per_turn": (
            round(list_cost_sum / list_cost_turns, 6) if list_cost_turns else None
        ),
    }


def summarize_traces(
    records: Sequence[dict[str, Any]],
    *,
    dates: Sequence[str],
    malformed_lines: int = 0,
    files_read: Sequence[str] = (),
) -> dict[str, Any]:
    """Compute full SLO metric summary from loaded v2 trace dicts."""
    status_counts: Counter[str] = Counter()
    kind_counts: Counter[str] = Counter()
    role_counts: Counter[str] = Counter()
    model_counts: Counter[str] = Counter()
    ttft_values: list[float] = []
    ttft_chat_values: list[float] = []
    first_event_values: list[float] = []
    duration_values: list[float] = []
    rounds_values: list[float] = []

    for row in records:
        status = str(row.get("status") or "ok")
        status_counts[status] += 1
        kind_counts[str(row.get("kind") or "stream")] += 1
        role_counts[str(row.get("role") or "unknown")] += 1
        model_counts[str(row.get("model") or "unknown")] += 1

        calls = row.get("tool_calls")
        has_tools = isinstance(calls, list) and len(calls) > 0
        ttft = _num(row.get("ttft_ms"))
        if ttft is not None:
            ttft_values.append(ttft)
            if not has_tools and status == "ok":
                ttft_chat_values.append(ttft)
        first_ev = _num(row.get("first_event_ms"))
        if first_ev is not None:
            first_event_values.append(first_ev)
        elif ttft is not None:
            first_event_values.append(ttft)
        dur = _num(row.get("duration_ms"))
        if dur is not None and status not in ("interrupted", "cancelled"):
            duration_values.append(dur)
        rnd = _num(row.get("rounds"))
        if rnd is not None and rnd > 0:
            rounds_values.append(rnd)

    total = len(records)
    cancelled = status_counts["cancelled"]
    errors = status_counts["error"]
    effective = total - cancelled
    non_error_rate = round((effective - errors) / effective, 4) if effective > 0 else None

    return {
        "window": {
            "start_date": dates[0] if dates else "",
            "end_date": dates[-1] if dates else "",
            "days": len(dates),
            "files_read": len(files_read),
            "malformed_lines": malformed_lines,
        },
        "turns": {
            "total": total,
            "ok": status_counts["ok"],
            "interrupted": status_counts["interrupted"],
            "cancelled": cancelled,
            "error": errors,
            "non_error_rate": non_error_rate,
            "by_kind": dict(kind_counts),
            "by_role": dict(role_counts),
            "by_model": dict(model_counts),
        },
        "latency_ms": {
            "ttft": _latency_stats(ttft_values),
            "ttft_chat": _latency_stats(ttft_chat_values),
            "first_event": _latency_stats(first_event_values),
            "duration": _latency_stats(duration_values),
        },
        "rounds": _latency_stats(rounds_values),
        "tools": _collect_tool_metrics(records),
        "hitl": _collect_hitl_metrics(records),
        "tokens_and_cost": _collect_token_and_cost_metrics(records),
    }


def _check_min(name: str, actual: float | None, threshold: float, fmt: str) -> SloCheckResult:
    if actual is None:
        return SloCheckResult(name=name, target=f">= {fmt}", actual="n/a", status="na")
    status = "pass" if actual >= threshold else "fail"
    actual_str = f"{actual * 100:.1f}%" if fmt.endswith("%") else f"{actual:.2f}"
    return SloCheckResult(name=name, target=f">= {fmt}", actual=actual_str, status=status)


def _check_max(
    name: str,
    actual: float | None,
    threshold: float,
    fmt: str,
    *,
    strict: bool = True,
    unit: str = "",
) -> SloCheckResult:
    op = "<" if strict else "<="
    if actual is None:
        return SloCheckResult(name=name, target=f"{op} {fmt}", actual="n/a", status="na")
    ok = actual < threshold if strict else actual <= threshold
    if unit == "s":
        actual_str = f"{actual / 1000:.2f}s"
    elif unit == "int":
        actual_str = f"{int(round(actual)):,}"
    else:
        actual_str = f"{actual:.2f}"
    return SloCheckResult(
        name=name,
        target=f"{op} {fmt}",
        actual=actual_str,
        status="pass" if ok else "fail",
    )


_DEFAULT_THRESHOLDS = SloThresholds()


def evaluate_slo(
    summary: dict[str, Any],
    thresholds: SloThresholds = _DEFAULT_THRESHOLDS,
) -> list[SloCheckResult]:
    """Compare summary metrics against the agreed SLO thresholds."""
    turns = summary["turns"]
    lat = summary["latency_ms"]
    rnd = summary["rounds"]
    tools = summary["tools"]
    tok = summary["tokens_and_cost"]
    cache_rate = (
        tok["multi_turn_cache_hit_rate"]
        if tok["multi_turn_cache_hit_rate"] is not None
        else tok["cache_hit_rate"]
    )
    ttft_chat = lat.get("ttft_chat") or lat["ttft"]
    ttft_target = ttft_chat if ttft_chat["count"] > 0 else lat["ttft"]
    return [
        _check_min(
            "对话回合非异常率", turns["non_error_rate"], thresholds.min_non_error_rate, "99.0%"
        ),
        _check_max(
            "纯对话 TTFT P50", ttft_target["p50"], thresholds.max_ttft_p50_ms, "2.50s", unit="s"
        ),
        _check_max(
            "纯对话 TTFT P95", ttft_target["p95"], thresholds.max_ttft_p95_ms, "5.00s", unit="s"
        ),
        _check_max(
            "全量首事件 P50",
            lat["first_event"]["p50"],
            thresholds.max_first_event_p50_ms,
            "3.00s",
            unit="s",
        ),
        _check_max(
            "全量首事件 P95",
            lat["first_event"]["p95"],
            thresholds.max_first_event_p95_ms,
            "5.50s",
            unit="s",
        ),
        _check_max(
            "总耗时 P50", lat["duration"]["p50"], thresholds.max_duration_p50_ms, "6.00s", unit="s"
        ),
        _check_max(
            "总耗时 P95", lat["duration"]["p95"], thresholds.max_duration_p95_ms, "12.00s", unit="s"
        ),
        _check_max(
            "推理轮次均值", rnd["mean"], thresholds.max_rounds_mean, "2.20", strict=False
        ),
        _check_max("推理轮次 P95", rnd["p95"], thresholds.max_rounds_p95, "4.00", strict=False),
        _check_min(
            "工具调用成功率", tools["success_rate"], thresholds.min_tool_success_rate, "98.0%"
        ),
        _check_min(
            "Prompt Cache 命中率（多轮优先）", cache_rate, thresholds.min_cache_hit_rate, "60.0%"
        ),
        _check_max(
            "单回合 Input Token P95",
            tok["p95_input_tokens"],
            thresholds.max_input_tokens_p95,
            "25,000",
            unit="int",
        ),
    ]


def _fmt_pct(value: float | None) -> str:
    return f"{value * 100:.1f}%" if value is not None else "n/a"


def _fmt_ms(value: float | None) -> str:
    return f"{value / 1000:.2f}s" if value is not None else "n/a"


def _fmt_usd(value: float | None) -> str:
    return f"${value:.6f}" if value is not None else "n/a"


def render_markdown(summary: dict[str, Any], checks: Sequence[SloCheckResult]) -> str:
    """Render a concise Markdown SLO digest suitable for chat, docs, or cron logs."""
    win = summary["window"]
    turns = summary["turns"]
    lat = summary["latency_ms"]
    rnd = summary["rounds"]
    tools = summary["tools"]
    hitl = summary["hitl"]
    tok = summary["tokens_and_cost"]
    badge = {"pass": "PASS", "fail": "FAIL", "na": "N/A"}

    lines = [
        f"# Saudade Agent v2 SLO Digest ({win['start_date']} ~ {win['end_date']})",
        "",
        (
            f"- **样本规模**: `{turns['total']}` 回合（`ok={turns['ok']}`, "
            f"`interrupted={turns['interrupted']}`, `cancelled={turns['cancelled']}`, "
            f"`error={turns['error']}`；读取 `{win['files_read']}` 文件，"
            f"跳过坏行 `{win['malformed_lines']}`）"
        ),
        f"- **角色分布**: `{turns['by_role']}` | **模型分布**: `{turns['by_model']}`",
        "",
        "## 1. SLO 验收总览",
        "",
        "| 指标 | 目标 | 实测 | 状态 |",
        "| :--- | :---: | :---: | :---: |",
    ]
    for item in checks:
        lines.append(f"| {item.name} | {item.target} | {item.actual} | **{badge[item.status]}** |")

    lines.extend(
        [
            "",
            "## 2. 延迟与执行明细",
            "",
            "| 维度 | 样本 | 均值 | P50 | P90 | P95 | 最大 |",
            "| :--- | :---: | :---: | :---: | :---: | :---: | :---: |",
            (
                f"| 纯对话 TTFT | {lat['ttft_chat']['count']} | "
                f"{_fmt_ms(lat['ttft_chat']['mean'])} | {_fmt_ms(lat['ttft_chat']['p50'])} | "
                f"{_fmt_ms(lat['ttft_chat']['p90'])} | {_fmt_ms(lat['ttft_chat']['p95'])} | "
                f"{_fmt_ms(lat['ttft_chat']['max'])} |"
            ),
            (
                f"| 全量 TTFT（含工具轮） | {lat['ttft']['count']} | "
                f"{_fmt_ms(lat['ttft']['mean'])} | {_fmt_ms(lat['ttft']['p50'])} | "
                f"{_fmt_ms(lat['ttft']['p90'])} | {_fmt_ms(lat['ttft']['p95'])} | "
                f"{_fmt_ms(lat['ttft']['max'])} |"
            ),
            (
                f"| 首事件延迟 | {lat['first_event']['count']} | "
                f"{_fmt_ms(lat['first_event']['mean'])} | {_fmt_ms(lat['first_event']['p50'])} | "
                f"{_fmt_ms(lat['first_event']['p90'])} | {_fmt_ms(lat['first_event']['p95'])} | "
                f"{_fmt_ms(lat['first_event']['max'])} |"
            ),
            (
                f"| 端到端总耗时 | {lat['duration']['count']} | "
                f"{_fmt_ms(lat['duration']['mean'])} | {_fmt_ms(lat['duration']['p50'])} | "
                f"{_fmt_ms(lat['duration']['p90'])} | {_fmt_ms(lat['duration']['p95'])} | "
                f"{_fmt_ms(lat['duration']['max'])} |"
            ),
            (
                f"| LLM 轮次 | {rnd['count']} | {rnd['mean'] or 'n/a'} | "
                f"{rnd['p50'] or 'n/a'} | {rnd['p90'] or 'n/a'} | "
                f"{rnd['p95'] or 'n/a'} | {rnd['max'] or 'n/a'} |"
            ),
            "",
            "## 3. 工具、HITL 与成本",
            "",
            (
                f"- **工具执行**: 已执行 `{tools['executed']}` 次（成功 `{tools['succeeded']}`，"
                f"失败 `{tools['failed']}`，成功率 `{_fmt_pct(tools['success_rate'])}`；"
                f"待确认 `{tools['pending']}`，用户拒绝 `{tools['rejected']}`）"
            ),
            (
                f"- **HITL 审批**: 触发 `{hitl['triggered_turns']}` 次，通过 `{hitl['approved']}`，"
                f"拒绝 `{hitl['rejected']}`，通过率 `{_fmt_pct(hitl['approval_rate'])}`"
            ),
            (
                f"- **Token 与缓存**: Input 总计 `{tok['total_input_tokens']:,}`"
                f"（均值 `{tok['avg_input_tokens'] or 'n/a'}` / "
                f"P95 `{tok['p95_input_tokens'] or 'n/a'}`），"
                f"Output 总计 `{tok['total_output_tokens']:,}`，"
                f"Cache Read 总计 `{tok['total_cache_read_tokens']:,}`"
                f"（全量命中 `{_fmt_pct(tok['cache_hit_rate'])}` / "
                f"多轮命中 `{_fmt_pct(tok['multi_turn_cache_hit_rate'])}`）"
            ),
            (
                f"- **供应商成本**: 实付 `{_fmt_usd(tok['provider_cost_usd_total'])}`，"
                f"牌价估值 `{_fmt_usd(tok['provider_list_cost_usd_total'])}`"
                f"（单回合均值 `{_fmt_usd(tok['avg_list_cost_usd_per_turn'])}`；"
                f"计费通道 `{tok['billing_sources']}`）"
            ),
        ]
    )
    if tools["top_failed"]:
        failed_parts = ", ".join(
            f"{item['tool']}({item['failed']}/{item['executed']})" for item in tools["top_failed"]
        )
        lines.append(f"- **高频失败工具**: {failed_parts}")
    return "\n".join(lines) + "\n"


def render_text(summary: dict[str, Any], checks: Sequence[SloCheckResult]) -> str:
    """Render compact plain-text digest for terminal and systemd logs."""
    win = summary["window"]
    turns = summary["turns"]
    tools = summary["tools"]
    hitl = summary["hitl"]
    tok = summary["tokens_and_cost"]
    lines = [
        f"Saudade Agent v2 SLO Digest [{win['start_date']}..{win['end_date']}]",
        (
            f"turns={turns['total']} ok={turns['ok']} interrupted={turns['interrupted']} "
            f"cancelled={turns['cancelled']} error={turns['error']} "
            f"malformed={win['malformed_lines']}"
        ),
        (
            f"tools executed={tools['executed']} ok={tools['succeeded']} fail={tools['failed']} "
            f"rejected={tools['rejected']} | hitl triggered={hitl['triggered_turns']} "
            f"approve={hitl['approved']} reject={hitl['rejected']}"
        ),
        (
            f"tokens in={tok['total_input_tokens']} out={tok['total_output_tokens']} "
            f"cache_read={tok['total_cache_read_tokens']} "
            f"cache_all={_fmt_pct(tok['cache_hit_rate'])} "
            f"cache_multi={_fmt_pct(tok['multi_turn_cache_hit_rate'])}"
        ),
        "SLO checks:",
    ]
    for item in checks:
        line = f"  [{item.status.upper():4s}] {item.name}: {item.actual} (target {item.target})"
        lines.append(line)
    return "\n".join(lines) + "\n"


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Compute SLO metrics from Saudade Agent v2 JSONL traces."
    )
    parser.add_argument(
        "--trace-dir",
        default=os.getenv("TRACE_DIR") or _DEFAULT_TRACE_DIR,
        help="Root directory containing {YYYYMMDD}/v2-traces.jsonl",
    )
    parser.add_argument(
        "--date",
        default=None,
        help="End date in YYYYMMDD (Asia/Shanghai, default: today)",
    )
    parser.add_argument(
        "--days",
        type=int,
        default=1,
        help="Number of trailing days to aggregate (default: 1)",
    )
    parser.add_argument("--role", default=None, help="Optional role filter (e.g. visitor, admin)")
    parser.add_argument("--model", default=None, help="Optional model name filter")
    parser.add_argument(
        "--format",
        choices=("markdown", "text", "json"),
        default="markdown",
        help="Output format (default: markdown)",
    )
    parser.add_argument(
        "--check-slo",
        action="store_true",
        help="Exit 1 on any SLO violation, 2 when turn count < --min-turns",
    )
    parser.add_argument(
        "--min-turns",
        type=int,
        default=1,
        help="Minimum turn count required by --check-slo (default: 1)",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point."""
    args = _build_parser().parse_args(list(argv) if argv is not None else None)
    dates = resolve_dates(args.date, args.days)
    records, malformed, files_read = load_traces(
        Path(args.trace_dir),
        dates,
        role=args.role,
        model=args.model,
    )
    summary = summarize_traces(
        records,
        dates=dates,
        malformed_lines=malformed,
        files_read=files_read,
    )
    checks = evaluate_slo(summary)

    if args.format == "json":
        payload = {"summary": summary, "slo_checks": [asdict(c) for c in checks]}
        sys.stdout.write(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
    elif args.format == "text":
        sys.stdout.write(render_text(summary, checks))
    else:
        sys.stdout.write(render_markdown(summary, checks))

    if not args.check_slo:
        return 0
    if summary["turns"]["total"] < args.min_turns:
        return 2
    return 1 if any(item.status == "fail" for item in checks) else 0


if __name__ == "__main__":
    raise SystemExit(main())
