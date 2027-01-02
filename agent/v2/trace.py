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

from agent.v2.redaction import redact_secrets, redact_with_report
from config.settings import settings

logger = logging.getLogger(__name__)
_SHANGHAI = ZoneInfo("Asia/Shanghai")
_REJECT_PREFIX = "用户取消了本次操作"


def _extract_usage(msg: AIMessage) -> tuple[int, int, int]:
    usage = getattr(msg, "usage_metadata", None)
    if isinstance(usage, dict):
        inp = int(usage.get("input_tokens") or 0)
        out = int(usage.get("output_tokens") or 0)
        details = usage.get("input_token_details")
        cached = int(details.get("cache_read") or 0) if isinstance(details, dict) else 0
        if inp or out or cached:
            return inp, out, cached

    meta = getattr(msg, "response_metadata", None)
    token_usage = meta.get("token_usage") if isinstance(meta, dict) else None
    if not isinstance(token_usage, dict):
        return 0, 0, 0
    inp = int(token_usage.get("prompt_tokens") or 0)
    out = int(token_usage.get("completion_tokens") or 0)
    prompt_details = token_usage.get("prompt_tokens_details")
    fallback_cached = (
        prompt_details.get("cached_tokens") if isinstance(prompt_details, dict) else 0
    )
    cached = int(token_usage.get("prompt_cache_hit_tokens") or fallback_cached or 0)
    return inp, out, cached


def _extract_billing(msg: AIMessage) -> dict[str, Any]:
    meta = getattr(msg, "response_metadata", None)
    if not isinstance(meta, dict):
        return {}
    billing = meta.get("provider_billing")
    return billing if isinstance(billing, dict) else {}


def _as_float(value: Any) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    return None


def _summarize_tool_args(args: Any) -> str:
    if not isinstance(args, dict) or not args:
        return "{}"
    try:
        raw = json.dumps(args, ensure_ascii=False, sort_keys=True, default=str)
    except Exception:  # noqa: BLE001
        raw = str(args)
    return redact_secrets(raw, profile="strict")[:400]


def _summarize_tool_output(content: Any) -> str:
    raw = content if isinstance(content, str) else str(content or "")
    compact = " ".join(raw.split())
    if not compact:
        return ""
    return redact_secrets(compact, profile="strict")[:500]


def _extract_ai_output_preview(msg: AIMessage) -> str:
    if isinstance(msg.content, str) and msg.content.strip():
        return redact_secrets(" ".join(msg.content.split()), profile="strict")[:320]
    if msg.tool_calls:
        names = [str(c.get("name") or "?") for c in msg.tool_calls[:8]]
        return f"[tool_calls: {', '.join(names)}]"
    return ""


def _extract_response_model(msg: AIMessage, fallback: str) -> str:
    meta = getattr(msg, "response_metadata", None)
    if isinstance(meta, dict):
        for key in ("model_name", "model"):
            val = meta.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
    return fallback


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
    hitl_decision: str | None = None
    trace_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    started_at: str = field(
        default_factory=lambda: datetime.now(_SHANGHAI).isoformat(timespec="seconds")
    )
    _t0: float = field(default_factory=time.monotonic)
    _round_start_ms: int = 0
    _round_ttft_ms: int | None = None
    first_event_ms: int | None = None
    ttft_ms: int | None = None
    rounds: int = 0
    llm_rounds: list[dict[str, Any]] = field(default_factory=list)
    reply_chars: int = 0
    _reply_chunks: list[str] = field(default_factory=list)
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    hitl_tools: list[str] = field(default_factory=list)
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    provider_billing_source: str | None = None
    provider_cost_usd: float | None = None
    provider_list_cost_usd: float | None = None
    redaction_count: int = 0
    redaction_rules: set[str] = field(default_factory=set)
    unverified_article_links: list[int] = field(default_factory=list)
    status: str = "ok"
    error: str | None = None

    def _mark_first_event(self) -> None:
        if self.first_event_ms is None:
            self.first_event_ms = int((time.monotonic() - self._t0) * 1000)

    def mark_token(self, text: str) -> None:
        self._mark_first_event()
        now_ms = int((time.monotonic() - self._t0) * 1000)
        if self.ttft_ms is None:
            self.ttft_ms = now_ms
        if self._round_ttft_ms is None:
            self._round_ttft_ms = max(0, now_ms - self._round_start_ms)
        if self.reply_chars < 320 and text:
            self._reply_chunks.append(text[: 320 - self.reply_chars])
        self.reply_chars += len(text)

    def record_update(self, data: dict[str, Any]) -> None:
        if "__interrupt__" in data:
            self._record_interrupt(data["__interrupt__"])
            return
        agent_update = data.get("agent") or data.get("model")
        if isinstance(agent_update, dict):
            self._record_agent_update(agent_update)
        for node_name in (
            "tools",
            "approval",
            "HumanInTheLoopMiddleware.after_model",
            "ToolCallLimitMiddleware.after_model",
        ):
            node_update = data.get(node_name)
            if isinstance(node_update, dict):
                self._record_tool_update(node_name, node_update)

    def _record_interrupt(self, interrupts: Any) -> None:
        self._mark_first_event()
        self.status = "interrupted"
        proposal = interrupts[0].value if interrupts else {}
        if isinstance(proposal, dict):
            if isinstance(proposal.get("items"), list):
                self.hitl_tools.extend(
                    str(item.get("tool") or "")
                    for item in proposal["items"]
                    if isinstance(item, dict)
                )
            elif isinstance(proposal.get("action_requests"), list):
                self.hitl_tools.extend(
                    str(req.get("name") or "")
                    for req in proposal["action_requests"]
                    if isinstance(req, dict)
                )

    def _accumulate_billing(self, msg: AIMessage) -> None:
        billing = _extract_billing(msg)
        if not billing:
            return
        source = billing.get("provider_billing_source")
        if isinstance(source, str) and source:
            self.provider_billing_source = source
        cost = _as_float(billing.get("provider_cost_usd"))
        if cost is not None:
            self.provider_cost_usd = (self.provider_cost_usd or 0.0) + cost
        list_cost = _as_float(billing.get("provider_list_cost_usd"))
        if list_cost is not None:
            self.provider_list_cost_usd = (self.provider_list_cost_usd or 0.0) + list_cost

    def _record_agent_update(self, agent_update: dict[str, Any]) -> None:
        self.rounds += 1
        now_ms = int((time.monotonic() - self._t0) * 1000)
        r_start = min(self._round_start_ms, now_ms)
        r_in = 0
        r_out = 0
        r_cached = 0
        r_cost: float | None = None
        r_model = self.model
        r_tools: list[str] = []
        r_preview = ""
        for msg in agent_update.get("messages", []):
            if not isinstance(msg, AIMessage):
                continue
            inp, out, cached = _extract_usage(msg)
            self.input_tokens += inp
            self.output_tokens += out
            self.cache_read_tokens += cached
            r_in += inp
            r_out += out
            r_cached += cached
            billing = _extract_billing(msg)
            cost_val = _as_float(billing.get("provider_cost_usd"))
            if cost_val is not None:
                r_cost = (r_cost or 0.0) + cost_val
            self._accumulate_billing(msg)
            r_model = _extract_response_model(msg, r_model)
            r_preview = _extract_ai_output_preview(msg) or r_preview
            if msg.tool_calls:
                self._mark_first_event()
            for call in msg.tool_calls or []:
                args = call.get("args")
                arg_keys = sorted(args.keys()) if isinstance(args, dict) else []
                tool_name = str(call.get("name") or "")
                r_tools.append(tool_name)
                self.tool_calls.append(
                    {
                        "call_id": str(call.get("id") or ""),
                        "name": tool_name,
                        "arg_keys": arg_keys,
                        "args_preview": _summarize_tool_args(args),
                        "status": "pending",
                        "started_ms": now_ms,
                    }
                )
        self.llm_rounds.append(
            {
                "round": self.rounds,
                "model": r_model,
                "started_ms": r_start,
                "ended_ms": max(r_start, now_ms),
                "ttft_ms": self._round_ttft_ms,
                "input_tokens": r_in,
                "output_tokens": r_out,
                "cache_read_tokens": r_cached,
                "cost_usd": round(r_cost, 6) if r_cost is not None else None,
                "tool_names": r_tools,
                "output_preview": r_preview,
            }
        )
        self._round_start_ms = now_ms
        self._round_ttft_ms = None

    def _resolve_tool_status(self, node_name: str, msg: ToolMessage) -> str:
        raw = str(msg.status or "success")
        if (
            node_name in {"approval", "HumanInTheLoopMiddleware.after_model"}
            and self.hitl_decision == "reject"
            and isinstance(msg.content, str)
            and (
                _REJECT_PREFIX in msg.content
                or msg.content.startswith("User rejected the tool call")
            )
        ):
            return "rejected"
        return raw

    def _record_tool_update(self, node_name: str, node_update: dict[str, Any]) -> None:
        for msg in node_update.get("messages", []):
            if isinstance(msg, ToolMessage):
                status = self._resolve_tool_status(node_name, msg)
                self._upsert_tool_status(
                    call_id=str(msg.tool_call_id or ""),
                    name=str(msg.name or ""),
                    status=status,
                    output_preview=_summarize_tool_output(msg.content),
                )
                meta = msg.additional_kwargs.get("redaction")
                if isinstance(meta, dict):
                    count = meta.get("count")
                    if isinstance(count, int) and count > 0:
                        self.redaction_count += count
                    rules = meta.get("rules")
                    if isinstance(rules, list):
                        self.redaction_rules.update(str(r) for r in rules if r)
        self._round_start_ms = int((time.monotonic() - self._t0) * 1000)
        self._round_ttft_ms = None

    def _upsert_tool_status(
        self,
        *,
        call_id: str,
        name: str,
        status: str,
        output_preview: str = "",
    ) -> None:
        ended_ms = int((time.monotonic() - self._t0) * 1000)
        for entry in self.tool_calls:
            if call_id and entry["call_id"] == call_id:
                entry["status"] = status
                entry["ended_ms"] = ended_ms
                started_ms = int(entry.get("started_ms") or 0)
                entry["duration_ms"] = max(0, ended_ms - started_ms)
                if output_preview:
                    entry["output_preview"] = output_preview
                return
        self.tool_calls.append(
            {
                "call_id": call_id,
                "name": name,
                "arg_keys": [],
                "args_preview": "{}",
                "output_preview": output_preview,
                "status": status,
                "started_ms": ended_ms,
                "ended_ms": ended_ms,
                "duration_ms": 0,
            }
        )

    def to_record(self) -> dict[str, Any]:
        preview_rep = redact_with_report(" ".join(self.message_preview.split()), profile="strict")
        preview = preview_rep.text[:160]
        raw_reply = " ".join("".join(self._reply_chunks).split())
        reply_rep = redact_with_report(raw_reply, profile="strict") if raw_reply else None
        reply_preview = reply_rep.text[:240] if reply_rep else ""
        redaction_count = (
            self.redaction_count + preview_rep.count + (reply_rep.count if reply_rep else 0)
        )
        redaction_rules = (
            set(self.redaction_rules)
            | set(preview_rep.rules)
            | (set(reply_rep.rules) if reply_rep else set())
        )
        safe_error = self.error
        if safe_error:
            err_rep = redact_with_report(safe_error, profile="strict")
            safe_error = err_rep.text
            redaction_count += err_rep.count
            redaction_rules.update(err_rep.rules)
        return {
            "trace_id": self.trace_id,
            "thread_id": self.thread_id,
            "uid": self.uid,
            "role": self.role,
            "conversation_id": self.conversation_id,
            "kind": self.kind,
            "started_at": self.started_at,
            "duration_ms": int((time.monotonic() - self._t0) * 1000),
            "first_event_ms": self.first_event_ms,
            "ttft_ms": self.ttft_ms,
            "rounds": self.rounds,
            "status": self.status,
            "model": self.model,
            "sha": os.getenv("DEPLOY_SHA", "")[:12],
            "message_preview": preview,
            "reply_preview": reply_preview,
            "reply_chars": self.reply_chars,
            "tool_calls": [
                {"name": t["name"], "arg_keys": t["arg_keys"], "status": t["status"]}
                for t in self.tool_calls
            ],
            "hitl_tools": self.hitl_tools,
            "hitl_decision": self.hitl_decision,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "cache_read_tokens": self.cache_read_tokens,
            "provider_billing_source": self.provider_billing_source,
            "provider_cost_usd": (
                round(self.provider_cost_usd, 6) if self.provider_cost_usd is not None else None
            ),
            "provider_list_cost_usd": (
                round(self.provider_list_cost_usd, 6)
                if self.provider_list_cost_usd is not None
                else None
            ),
            "redaction_count": redaction_count,
            "redaction_rules": sorted(redaction_rules),
            "unverified_article_links": list(self.unverified_article_links),
            "error": safe_error,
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
    """Persist a completed turn trace to JSONL and export OTLP/Langfuse spans when configured."""
    record = trace.to_record()
    await asyncio.to_thread(write_trace_sync, record, base_dir=base_dir)
    from agent.v2.observability import export_turn_otlp, resolve_otlp_config

    cfg = resolve_otlp_config()
    if cfg is not None:
        otlp_record = {
            **record,
            "tool_calls": list(trace.tool_calls),
            "llm_rounds": list(trace.llm_rounds),
            "provider": settings.llm_provider,
            "temperature": settings.llm_temperature,
            "max_tokens": settings.llm_max_tokens,
        }
        await export_turn_otlp(otlp_record, config=cfg)
