"""Structured JSONL trace recording for v2 LangGraph turns (non-blocking, credential-free)."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from langchain_core.messages import AIMessage, ToolMessage

from config.settings import settings

logger = logging.getLogger(__name__)
_SHANGHAI = ZoneInfo("Asia/Shanghai")


def _extract_usage(msg: AIMessage) -> tuple[int, int, int]:
    usage = getattr(msg, "usage_metadata", None)
    if not isinstance(usage, dict):
        return 0, 0, 0
    inp = int(usage.get("input_tokens") or 0)
    out = int(usage.get("output_tokens") or 0)
    details = usage.get("input_token_details")
    cached = int(details.get("cache_read") or 0) if isinstance(details, dict) else 0
    return inp, out, cached


@dataclass
class TurnTrace:
    """Mutable accumulator capturing one v2 stream/approval turn without secrets."""

    thread_id: str
    uid: int
    role: str
    conversation_id: int
    kind: str
    message_preview: str
    model: str
    trace_id: str = field(default_factory=lambda: uuid.uuid4().hex[:16])
    started_at: str = field(
        default_factory=lambda: datetime.now(_SHANGHAI).isoformat(timespec="seconds")
    )
    _t0: float = field(default_factory=time.monotonic)
    ttft_ms: int | None = None
    rounds: int = 0
    reply_chars: int = 0
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    hitl_tools: list[str] = field(default_factory=list)
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    status: str = "ok"
    error: str | None = None

    def mark_token(self, text: str) -> None:
        if self.ttft_ms is None:
            self.ttft_ms = int((time.monotonic() - self._t0) * 1000)
        self.reply_chars += len(text)

    def record_update(self, data: dict[str, Any]) -> None:
        if "__interrupt__" in data:
            self._record_interrupt(data["__interrupt__"])
            return
        agent_update = data.get("agent")
        if isinstance(agent_update, dict):
            self._record_agent_update(agent_update)
        for node_name in ("tools", "approval"):
            node_update = data.get(node_name)
            if isinstance(node_update, dict):
                self._record_tool_update(node_update)

    def _record_interrupt(self, interrupts: Any) -> None:
        self.status = "interrupted"
        proposal = interrupts[0].value if interrupts else {}
        if isinstance(proposal, dict):
            self.hitl_tools.extend(
                str(item.get("tool") or "")
                for item in proposal.get("items", [])
                if isinstance(item, dict)
            )

    def _record_agent_update(self, agent_update: dict[str, Any]) -> None:
        self.rounds += 1
        for msg in agent_update.get("messages", []):
            if not isinstance(msg, AIMessage):
                continue
            inp, out, cached = _extract_usage(msg)
            self.input_tokens += inp
            self.output_tokens += out
            self.cache_read_tokens += cached
            for call in msg.tool_calls or []:
                args = call.get("args")
                arg_keys = sorted(args.keys()) if isinstance(args, dict) else []
                self.tool_calls.append(
                    {
                        "call_id": str(call.get("id") or ""),
                        "name": str(call.get("name") or ""),
                        "arg_keys": arg_keys,
                        "status": "pending",
                    }
                )

    def _record_tool_update(self, node_update: dict[str, Any]) -> None:
        for msg in node_update.get("messages", []):
            if isinstance(msg, ToolMessage):
                self._mark_tool_status(msg.tool_call_id, str(msg.status or "success"))

    def _mark_tool_status(self, call_id: str, status: str) -> None:
        for entry in self.tool_calls:
            if entry["call_id"] == call_id:
                entry["status"] = status
                return

    def to_record(self) -> dict[str, Any]:
        return {
            "trace_id": self.trace_id,
            "thread_id": self.thread_id,
            "uid": self.uid,
            "role": self.role,
            "conversation_id": self.conversation_id,
            "kind": self.kind,
            "started_at": self.started_at,
            "duration_ms": int((time.monotonic() - self._t0) * 1000),
            "ttft_ms": self.ttft_ms,
            "rounds": self.rounds,
            "status": self.status,
            "model": self.model,
            "sha": os.getenv("DEPLOY_SHA", "")[:12],
            "message_preview": self.message_preview[:160],
            "reply_chars": self.reply_chars,
            "tool_calls": [
                {"name": t["name"], "arg_keys": t["arg_keys"], "status": t["status"]}
                for t in self.tool_calls
            ],
            "hitl_tools": self.hitl_tools,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "cache_read_tokens": self.cache_read_tokens,
            "error": self.error,
        }


def write_trace_sync(record: dict[str, Any], *, base_dir: Path | None = None) -> Path | None:
    """Append one compact JSONL line under `{TRACE_DIR}/{YYYYMMDD}/v2-traces.jsonl`."""
    root = base_dir or Path(settings.trace_dir)
    day = datetime.now(_SHANGHAI).strftime("%Y%m%d")
    target = root / day / "v2-traces.jsonl"
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n"
        with target.open("a", encoding="utf-8") as fh:
            fh.write(line)
        return target
    except OSError:
        logger.warning("[v2.trace] failed to write trace to %s", target, exc_info=True)
        return None


async def record_v2_trace(trace: TurnTrace, *, base_dir: Path | None = None) -> None:
    """Persist a completed turn trace on a worker thread without blocking SSE."""
    await asyncio.to_thread(write_trace_sync, trace.to_record(), base_dir=base_dir)
