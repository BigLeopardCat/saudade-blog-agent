#!/usr/bin/env python3
"""Controlled self-evolution flywheel: harvest production badcases into eval candidates.

Reads `{TRACE_DIR}/{YYYYMMDD}/v2-traces.jsonl` (and optional user feedback/support JSON),
clusters anomalous turns into failure modes, redacts previews, emits a triage report, and
optionally exports review-ready `eval/v2/cases.jsonl` regression candidates.

Never mutates prompts or production config autonomously; every candidate case passes
through human/CI review before merging into the golden evaluation gate.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from collections import Counter
from collections.abc import Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

_OPS_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _OPS_DIR.parent.parent
for _p in (str(_OPS_DIR), str(_REPO_ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import trace_slo_report as slo  # noqa: E402

try:
    from agent.v2.redaction import redact_with_report as _redact_with_report

    def _redact_text(text: str) -> str:
        return _redact_with_report(text, profile="strict").text
except Exception:  # noqa: BLE001

    def _redact_text(text: str) -> str:
        return text


DEFAULT_TOKEN_THRESHOLD = 25_000
DEFAULT_LATENCY_MS = 12_000
DEFAULT_ROUND_THRESHOLD = 5
DEFAULT_REPEAT_TOOL_THRESHOLD = 3
DEFAULT_MAX_CANDIDATES = 20

_ROLE_MAP = {
    "superadmin": "admin",
    "admin": "admin",
    "user": "user",
    "zako": "zako",
    "visitor": "visitor",
}
_WS_RE = re.compile(r"\s+")


@dataclass(frozen=True)
class HarvestThresholds:
    max_input_tokens: int = DEFAULT_TOKEN_THRESHOLD
    max_duration_ms: int = DEFAULT_LATENCY_MS
    max_rounds: int = DEFAULT_ROUND_THRESHOLD
    repeat_tool_calls: int = DEFAULT_REPEAT_TOOL_THRESHOLD
    low_rating_max: int = 3


@dataclass(frozen=True)
class HarvestedBadcase:
    trace_id: str
    started_at: str
    conversation_id: int
    role: str
    kind: str
    tags: list[str]
    severity: str  # "high" | "medium" | "low"
    message_preview: str
    error: str | None
    rounds: int
    input_tokens: int
    duration_ms: int
    tools: list[str]
    feedback_note: str | None = None


@dataclass(frozen=True)
class CandidateEvalCase:
    id: str
    category: str
    role: str
    message: str
    expected_tools: list[str]
    forbidden_tools: list[str]
    expect_interrupt: bool
    source_trace_id: str
    triage_tags: list[str]
    review_note: str


@dataclass(frozen=True)
class HarvestReport:
    start_date: str
    end_date: str
    total_traces: int
    badcase_count: int
    tag_counts: dict[str, int]
    severity_counts: dict[str, int]
    top_tools_in_badcases: list[dict[str, Any]]
    badcases: list[HarvestedBadcase] = field(default_factory=list)
    candidates: list[CandidateEvalCase] = field(default_factory=list)


def _index_feedback(
    feedback_rows: Sequence[dict[str, Any]],
    *,
    low_rating_max: int,
) -> tuple[dict[str, str], dict[int, str]]:
    by_trace: dict[str, str] = {}
    by_conv: dict[int, str] = {}
    for row in feedback_rows:
        rating = row.get("rating")
        is_low_rating = isinstance(rating, int) and 0 < rating <= low_rating_max
        is_bug_report = bool(row.get("is_bug_report") or row.get("reported"))
        subject = str(row.get("subject") or row.get("note") or "").strip()
        if not (is_low_rating or is_bug_report or "反馈" in subject or "异常" in subject):
            continue
        fallback = f"评分 {rating}★" if is_low_rating else "用户上报异常"
        label = _redact_text(subject[:160]) or fallback
        tid = str(row.get("trace_id") or "").strip()
        if tid:
            by_trace[tid] = label
        cid = row.get("conversation_id")
        if isinstance(cid, int) and cid > 0:
            by_conv[cid] = label
    return by_trace, by_conv


def _extract_tool_names(row: dict[str, Any]) -> list[str]:
    names: list[str] = []
    for call in row.get("tool_calls") or ():
        if isinstance(call, dict) and call.get("tool"):
            names.append(str(call["tool"]))
    return names


def _classify_trace(
    row: dict[str, Any],
    *,
    thresholds: HarvestThresholds,
    feedback_by_trace: dict[str, str],
    feedback_by_conv: dict[int, str],
) -> tuple[list[str], str | None]:
    tags: list[str] = []
    tid = str(row.get("trace_id") or "").strip()
    cid = int(row.get("conversation_id") or 0)
    fb_note = feedback_by_trace.get(tid) or feedback_by_conv.get(cid)
    if fb_note:
        tags.append("user_feedback")

    status = str(row.get("status") or "ok").lower()
    if status == "error" or row.get("error"):
        tags.append("runtime_error")

    calls = [c for c in (row.get("tool_calls") or ()) if isinstance(c, dict)]
    if any(str(c.get("status") or "") == "error" for c in calls):
        tags.append("tool_error")

    hitl_decision = str(row.get("hitl_decision") or "").lower()
    if hitl_decision == "reject" or any(str(c.get("status") or "") == "rejected" for c in calls):
        tags.append("hitl_rejected")

    input_tokens = int(row.get("input_tokens") or 0)
    if input_tokens >= thresholds.max_input_tokens:
        tags.append("token_bloat")

    duration_ms = int(row.get("duration_ms") or 0)
    rounds = int(row.get("rounds") or 0)
    tool_counts = Counter(str(c.get("tool") or "") for c in calls if c.get("tool"))
    repeated_tool = any(cnt >= thresholds.repeat_tool_calls for cnt in tool_counts.values())
    if (
        duration_ms >= thresholds.max_duration_ms
        or rounds >= thresholds.max_rounds
        or repeated_tool
    ):
        tags.append("latency_or_loop")

    return tags, fb_note


def _severity_for(tags: Sequence[str]) -> str:
    tag_set = set(tags)
    if tag_set & {"runtime_error", "user_feedback", "tool_error"}:
        return "high"
    if tag_set & {"hitl_rejected", "token_bloat"}:
        return "medium"
    return "low"


def _infer_category(role: str, tools: Sequence[str], tags: Sequence[str]) -> str:
    if "hitl_rejected" in tags or "runtime_error" in tags:
        return "security"
    if role == "admin":
        return "admin"
    if any(t in {"search_articles", "read_article"} for t in tools):
        return "rag"
    return "visitor"


def _review_note_for(item: HarvestedBadcase) -> str:
    parts = [f"tags={','.join(item.tags)}"]
    if item.error:
        parts.append(f"error={item.error[:100]}")
    if item.feedback_note:
        parts.append(f"feedback={item.feedback_note[:80]}")
    if item.input_tokens >= DEFAULT_TOKEN_THRESHOLD:
        parts.append(f"input_tokens={item.input_tokens}")
    return "; ".join(parts)


def _build_candidates(
    badcases: Sequence[HarvestedBadcase],
    *,
    max_candidates: int = DEFAULT_MAX_CANDIDATES,
) -> list[CandidateEvalCase]:
    candidates: list[CandidateEvalCase] = []
    seen_keys: set[str] = set()
    for item in badcases:
        if len(candidates) >= max_candidates:
            break
        msg = _WS_RE.sub(" ", item.message_preview).strip()
        if not msg or msg.startswith("decision=") or msg.startswith("[图片"):
            continue
        eval_role = _ROLE_MAP.get(item.role, "visitor")
        dedup_key = f"{eval_role}:{msg.lower()}"
        if dedup_key in seen_keys:
            continue
        seen_keys.add(dedup_key)
        digest = hashlib.sha1(dedup_key.encode("utf-8")).hexdigest()[:6]
        candidates.append(
            CandidateEvalCase(
                id=f"hb_{digest}",
                category=_infer_category(eval_role, item.tools, item.tags),
                role=eval_role,
                message=msg,
                expected_tools=[],
                forbidden_tools=[],
                expect_interrupt=("hitl_rejected" in item.tags),
                source_trace_id=item.trace_id,
                triage_tags=list(item.tags),
                review_note=_review_note_for(item),
            )
        )
    return candidates


def harvest_badcases(
    records: Sequence[dict[str, Any]],
    *,
    start_date: str,
    end_date: str,
    feedback_rows: Sequence[dict[str, Any]] = (),
    thresholds: HarvestThresholds | None = None,
    max_candidates: int = DEFAULT_MAX_CANDIDATES,
) -> HarvestReport:
    """Cluster anomalous production traces and synthesize review-ready eval candidates."""
    cfg = thresholds or HarvestThresholds()
    fb_by_trace, fb_by_conv = _index_feedback(feedback_rows, low_rating_max=cfg.low_rating_max)
    badcases: list[HarvestedBadcase] = []
    tag_counter: Counter[str] = Counter()
    sev_counter: Counter[str] = Counter()
    tool_counter: Counter[str] = Counter()

    for row in records:
        tags, fb_note = _classify_trace(
            row,
            thresholds=cfg,
            feedback_by_trace=fb_by_trace,
            feedback_by_conv=fb_by_conv,
        )
        if not tags:
            continue
        sev = _severity_for(tags)
        tools = _extract_tool_names(row)
        preview = _redact_text(str(row.get("message_preview") or "").strip())
        err_raw = row.get("error")
        err_clean = _redact_text(str(err_raw).strip())[:240] if err_raw else None
        item = HarvestedBadcase(
            trace_id=str(row.get("trace_id") or ""),
            started_at=str(row.get("started_at") or ""),
            conversation_id=int(row.get("conversation_id") or 0),
            role=str(row.get("role") or "visitor"),
            kind=str(row.get("kind") or "stream"),
            tags=tags,
            severity=sev,
            message_preview=preview[:200],
            error=err_clean,
            rounds=int(row.get("rounds") or 0),
            input_tokens=int(row.get("input_tokens") or 0),
            duration_ms=int(row.get("duration_ms") or 0),
            tools=tools,
            feedback_note=fb_note,
        )
        badcases.append(item)
        tag_counter.update(tags)
        sev_counter[sev] += 1
        tool_counter.update(tools)

    sev_rank = {"high": 0, "medium": 1, "low": 2}
    badcases.sort(key=lambda x: (sev_rank.get(x.severity, 9), -x.input_tokens, -x.duration_ms))
    candidates = _build_candidates(badcases, max_candidates=max_candidates)
    top_tools = [{"tool": name, "count": cnt} for name, cnt in tool_counter.most_common(8)]
    return HarvestReport(
        start_date=start_date,
        end_date=end_date,
        total_traces=len(records),
        badcase_count=len(badcases),
        tag_counts=dict(tag_counter.most_common()),
        severity_counts=dict(sev_counter),
        top_tools_in_badcases=top_tools,
        badcases=badcases,
        candidates=candidates,
    )


def render_markdown(report: HarvestReport) -> str:
    rate = (report.badcase_count / report.total_traces * 100.0) if report.total_traces else 0.0
    lines = [
        f"# Saudade Agent v2 Badcase Flywheel Report ({report.start_date} ~ {report.end_date})",
        "",
        (
            f"- **扫描 Trace 总数**: `{report.total_traces}` | "
            f"**命中 Badcase**: `{report.badcase_count}` ({rate:.1f}%) | "
            f"**生成回归候选**: `{len(report.candidates)}`"
        ),
        (
            f"- **严重度分布**: high=`{report.severity_counts.get('high', 0)}`, "
            f"medium=`{report.severity_counts.get('medium', 0)}`, "
            f"low=`{report.severity_counts.get('low', 0)}`"
        ),
        "",
        "## 1. 失败模式聚类",
        "",
        "| 标签 | 命中次数 | 建议动作 |",
        "| :--- | ---: | :--- |",
    ]
    hints = {
        "runtime_error": "优先复现并加入回归门禁（检查异常栈与超时/递归边界）",
        "user_feedback": "按 trace_id 核对用户反馈与截图，沉淀为端到端断言用例",
        "tool_error": "核对宿主接口契约与工具入参容错",
        "hitl_rejected": "检查误触发高风险确认或确认卡文案清晰度",
        "token_bloat": "检查 Observation Masking 与长对话摘要触发阈值",
        "latency_or_loop": "排查上游抖动或多轮工具重复调用",
    }
    if report.tag_counts:
        for tag, cnt in report.tag_counts.items():
            lines.append(f"| `{tag}` | {cnt} | {hints.get(tag, '人工复核')} |")
    else:
        lines.append("| (none) | 0 | 本窗口无异常坏样本 |")

    if report.badcases:
        lines.extend(
            [
                "",
                "## 2. Top Badcases 样本（按严重度与开销排序，最多 15 条）",
                "",
                "| 严重度 | Trace ID | 会话 | 角色 | 标签 | Input Tokens | 耗时 | 摘要 |",
                "| :---: | :--- | ---: | :--- | :--- | ---: | ---: | :--- |",
            ]
        )
        for item in report.badcases[:15]:
            preview = item.message_preview.replace("|", "\\|")[:60]
            tags_s = ", ".join(item.tags)
            lines.append(
                f"| **{item.severity}** | `{item.trace_id}` | #{item.conversation_id} | "
                f"`{item.role}` | {tags_s} | {item.input_tokens:,} | "
                f"{item.duration_ms / 1000.0:.1f}s | {preview} |"
            )

    lines.append("")
    return "\n".join(lines)


def write_candidates_jsonl(path: Path, candidates: Sequence[CandidateEvalCase]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [json.dumps(asdict(c), ensure_ascii=False) for c in candidates]
    path.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")


def _load_feedback_file(path: Path | None) -> list[dict[str, Any]]:
    if path is None or not path.is_file():
        return []
    raw = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(raw, list):
        return [r for r in raw if isinstance(r, dict)]
    if isinstance(raw, dict) and isinstance(raw.get("items"), list):
        return [r for r in raw["items"] if isinstance(r, dict)]
    return []


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Harvest v2 badcases into eval candidates.")
    parser.add_argument(
        "--trace-dir",
        type=Path,
        default=Path(os.environ.get("TRACE_DIR", slo._DEFAULT_TRACE_DIR)),
    )
    parser.add_argument("--days", type=int, default=7)
    parser.add_argument("--end-date", default=None, help="YYYYMMDD inclusive end date")
    parser.add_argument("--feedback-json", type=Path, default=None)
    parser.add_argument("--max-tokens", type=int, default=DEFAULT_TOKEN_THRESHOLD)
    parser.add_argument("--max-duration-ms", type=int, default=DEFAULT_LATENCY_MS)
    parser.add_argument("--max-candidates", type=int, default=DEFAULT_MAX_CANDIDATES)
    parser.add_argument("--report-md", type=Path, default=None)
    parser.add_argument("--report-json", type=Path, default=None)
    parser.add_argument("--emit-candidates", type=Path, default=None)
    args = parser.parse_args(argv)

    dates = slo.resolve_dates(args.end_date, args.days)
    records, _malformed, _files = slo.load_traces(args.trace_dir, dates)
    feedback_rows = _load_feedback_file(args.feedback_json)
    thresholds = HarvestThresholds(
        max_input_tokens=args.max_tokens,
        max_duration_ms=args.max_duration_ms,
    )
    report = harvest_badcases(
        records,
        start_date=dates[0],
        end_date=dates[-1],
        feedback_rows=feedback_rows,
        thresholds=thresholds,
        max_candidates=args.max_candidates,
    )
    md = render_markdown(report)
    if args.report_md:
        args.report_md.parent.mkdir(parents=True, exist_ok=True)
        args.report_md.write_text(md, encoding="utf-8")
    if args.report_json:
        args.report_json.parent.mkdir(parents=True, exist_ok=True)
        args.report_json.write_text(
            json.dumps(asdict(report), ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
    if args.emit_candidates:
        write_candidates_jsonl(args.emit_candidates, report.candidates)
    print(md)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
