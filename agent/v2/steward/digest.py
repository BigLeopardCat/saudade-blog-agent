"""Zero-token weekly Steward proposal sweep from traces, RAG misses, and user scores."""

from __future__ import annotations

import json
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx

from agent.v2.steward.models import LedgerEntry, ProposalPriority, StewardProposal
from agent.v2.steward.store import StewardStore
from agent.v2.watchdog import WatchdogFinding, _post_internal_notice, _post_webhook
from config.settings import settings

_SHANGHAI = ZoneInfo("Asia/Shanghai")
_STATE_KEY = "weekly_proposal_last_run"
WEEKLY_INTERVAL_SECONDS = 7 * 24 * 3600


def _count_trace_errors(trace_root: Path, *, days: int) -> tuple[int, int]:
    if not trace_root.is_dir():
        return 0, 0
    today = datetime.now(_SHANGHAI).date()
    total = 0
    errors = 0
    for offset in range(days):
        day_str = (today - timedelta(days=offset)).strftime("%Y%m%d")
        path = trace_root / day_str / "v2-traces.jsonl"
        if not path.is_file():
            continue
        for raw in path.read_text(encoding="utf-8", errors="ignore").splitlines():
            if not raw.strip():
                continue
            try:
                row = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(row, dict):
                continue
            total += 1
            if row.get("status") == "error":
                errors += 1
    return total, errors


def _count_recent_jsonl(
    path: Path,
    *,
    cutoff_iso: str,
    predicate: Any = None,
) -> int:
    if not path.is_file():
        return 0
    count = 0
    try:
        lines = path.read_text(encoding="utf-8", errors="ignore").splitlines()
    except OSError:
        return 0
    for raw in lines:
        if not raw.strip():
            continue
        try:
            row = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(row, dict):
            continue
        ts = str(row.get("ts") or "")
        if ts and ts < cutoff_iso:
            continue
        if predicate is None or predicate(row):
            count += 1
    return count


def _is_low_feedback(row: dict[str, Any]) -> bool:
    name = str(row.get("name") or "")
    val = row.get("value")
    if name == "error_feedback":
        return True
    return isinstance(val, int | float) and float(val) <= 3.0


async def run_weekly_proposal_sweep(
    store: StewardStore,
    *,
    owner_uid: int = 1,
    trace_dir: Path | None = None,
    now_ts: float | None = None,
    webhook_url: str = "",
    internal_message_secret: str = "",
    backend_base: str = "",
    transport: httpx.AsyncBaseTransport | None = None,
) -> StewardProposal | None:
    """Emit at most one weekly `StewardProposal` when actionable quality signals accumulate."""
    now = time.time() if now_ts is None else now_ts
    prev = await store.get_state(owner_uid, _STATE_KEY)
    last_ts = float(prev.get("ts") or 0.0) if isinstance(prev, dict) else 0.0
    if last_ts > 0 and (now - last_ts) < WEEKLY_INTERVAL_SECONDS:
        return None

    root = trace_dir or Path(settings.trace_dir)
    cutoff = (datetime.now(UTC) - timedelta(days=7)).isoformat(timespec="seconds")
    total_turns, error_turns = _count_trace_errors(root, days=7)
    rag_misses = _count_recent_jsonl(root / "rag_misses.jsonl", cutoff_iso=cutoff)
    low_scores = _count_recent_jsonl(
        root / "feedback_scores.jsonl", cutoff_iso=cutoff, predicate=_is_low_feedback
    )

    await store.set_state(owner_uid, _STATE_KEY, {"ts": now})
    if error_turns == 0 and rag_misses < 3 and low_scores == 0:
        return None

    priority: ProposalPriority = "P1" if (error_turns >= 3 or low_scores > 0) else "P2"
    week_label = datetime.now(_SHANGHAI).strftime("%Y-%m-%d")
    title = f"周度运营诊断建议（{week_label}）"
    rationale = (
        f"近 7 天共观测 {total_turns} 轮对话：错误 {error_turns} 轮、"
        f"低分/报错反馈 {low_scores} 条、RAG 零命中/低置信度 {rag_misses} 次。"
        "建议在 Gemini MCP 调用 `ops_feedback_digest(days=7)` 复盘具体 trace 与检索缺口，"
        "并用 `scripts/ops/trace_to_eval.py` 沉淀回归用例。"
    )
    proposal = await store.create_proposal(
        StewardProposal(
            owner_uid=owner_uid,
            priority=priority,
            category="digest",
            title=title,
            rationale=rationale,
            recommended_op={"tool": "ops_feedback_digest", "args": {"days": 7}},
        )
    )
    finding = WatchdogFinding(
        signature=f"steward:weekly:{week_label}",
        title=f"{title}（{proposal.id}）",
        detail=rationale,
    )
    action_taken = "proposal_only"
    if webhook_url.strip():
        ok = await _post_webhook(webhook_url, finding, transport=transport)
        action_taken = "webhook" if ok else "webhook_failed"
    elif internal_message_secret.strip():
        ok = await _post_internal_notice(
            backend_base,
            internal_message_secret,
            owner_uid,
            finding,
            now_ts=now,
            transport=transport,
        )
        action_taken = "internal_notice" if ok else "internal_notice_failed"
    await store.append_ledger(
        LedgerEntry(
            owner_uid=owner_uid,
            trigger_type="schedule",
            category="digest",
            autonomy_level="L3",
            summary=f"[周报提案] {title}",
            target_ref=proposal.id,
            action_taken=action_taken,
        )
    )
    return proposal
