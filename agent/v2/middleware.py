"""Official LangChain 1.x middleware for ephemeral per-turn context injection (ADR-0041)."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Sequence
from contextvars import ContextVar
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from langchain.agents.middleware import AgentMiddleware, ModelRequest, ModelResponse
from langchain.tools.tool_node import ToolCallRequest
from langchain_core.messages import AIMessage, AnyMessage, HumanMessage, ToolMessage
from langgraph.types import Command

from agent.v2.media import parse_weather_brief
from agent.v2.redaction import redact_tool_message
from agent.v2.state import RunContext

logger = logging.getLogger(__name__)
_SHANGHAI = ZoneInfo("Asia/Shanghai")
_current_tool_call_id: ContextVar[str] = ContextVar("v2_tool_call_id", default="")
_KEEP_RECENT_IMAGE_TURNS = 2
_STALE_IMAGE_PLACEHOLDER = "[历史图片已省略]"
_ABANDONED_TOOL_FALLBACK = "上一轮工具调用未完成，已自动中止。"


def current_tool_call_id() -> str:
    """Return the active LangGraph `tool_call_id` inside a tool invocation, or empty string."""
    return _current_tool_call_id.get()


def _clean_single_line(raw: Any, *, max_len: int) -> str:
    if not isinstance(raw, str):
        return ""
    cleaned = "".join(ch for ch in raw.strip() if ord(ch) >= 32 and ord(ch) != 127)
    return cleaned[:max_len]


def _format_quota_part(chat_quota: Any) -> str:
    if not isinstance(chat_quota, dict):
        return ""
    if chat_quota.get("unlimited") is True:
        return "对话额度: 不限"
    used = chat_quota.get("used")
    limit = chat_quota.get("limit")
    remaining = chat_quota.get("remaining")
    if isinstance(used, int) and isinstance(limit, int) and limit > 0:
        rem = remaining if isinstance(remaining, int) else max(0, limit - used)
        return f"对话额度: 已用 {used}/{limit}（剩余 {rem}）"
    return ""


def _append_page_parts(page_context: Any, parts: list[str]) -> str:
    if not isinstance(page_context, dict):
        return ""
    url = _clean_single_line(
        page_context.get("url") or page_context.get("current_url") or page_context.get("path"),
        max_len=200,
    )
    title = _clean_single_line(
        page_context.get("title") or page_context.get("page_title"),
        max_len=120,
    )
    article_id = page_context.get("article_id")
    if url:
        parts.append(f"当前页面: {url}")
    if isinstance(article_id, int) and article_id > 0:
        parts.append(f"当前文章ID: #{article_id}")
    if title:
        parts.append(f"页面标题: {title}")
    dark_mode = str(page_context.get("dark_mode") or "").strip().lower()
    if dark_mode in {"on", "off"}:
        parts.append(f"深色模式: {'开' if dark_mode == 'on' else '关'}")
    effects = _clean_single_line(page_context.get("effects"), max_len=120)
    if effects:
        parts.append(f"当前特效: {effects}")
    weather_brief = parse_weather_brief(page_context.get("weather"))
    if weather_brief:
        parts.append(f"位置/天气(IP估算): {weather_brief}")
    raw_excerpt = str(page_context.get("page_excerpt") or page_context.get("excerpt") or "").strip()
    if not raw_excerpt:
        return ""
    lines = [line.strip() for line in raw_excerpt.splitlines() if line.strip()]
    return "\n".join(lines)[:1200]


def build_stable_turn_header(ctx: RunContext) -> str:
    """Build compact, turn-frozen identity/timestamp metadata safe to persist in `HumanMessage`.

    Persisting this tiny header (without volatile `page_excerpt` or `chat_quota`) ensures
    Turn N's `HumanMessage` stays byte-identical on Turn N+1, preserving KV Prompt Cache
    across turns whenever no volatile page excerpt is attached.
    """
    current = (ctx.now or datetime.now(_SHANGHAI)).strftime("%Y-%m-%d %H:%M")
    parts = [f"时间: {current}", f"角色: {ctx.role.value}"]
    if ctx.uid > 0:
        parts.append(f"用户ID: {ctx.uid}")
    return f"[上下文: {' | '.join(parts)}]"


def build_stable_turn_message(
    content: str | list[Any],
    ctx: RunContext,
    *,
    turn_id: str = "",
) -> HumanMessage:
    """Create a `HumanMessage` with frozen turn metadata for cross-turn KV cache stability."""
    header = build_stable_turn_header(ctx)
    kwargs: dict[str, Any] = {"_stable_turn_header": True}
    clean_turn_id = turn_id.strip()
    if clean_turn_id:
        kwargs["turn_id"] = clean_turn_id
    if isinstance(content, str):
        body = f"{header}\n\n{content.strip()}" if content.strip() else header
        return HumanMessage(content=body, additional_kwargs=kwargs)
    decorated = _decorate_multimodal_content(list(content), header)
    return HumanMessage(content=decorated, additional_kwargs=kwargs)


def _build_volatile_ephemeral_block(ctx: RunContext) -> str:
    """Format only volatile per-turn context (quota, page URL/title/excerpt, weather, UI)."""
    parts: list[str] = []
    quota_part = _format_quota_part(dict(ctx.chat_quota) if ctx.chat_quota is not None else None)
    if quota_part:
        parts.append(quota_part)
    page_excerpt = _append_page_parts(
        dict(ctx.page_context) if ctx.page_context is not None else None,
        parts,
    )
    if not parts and not page_excerpt:
        return ""
    header = f"[当前状态: {' | '.join(parts)}]" if parts else ""
    if page_excerpt:
        excerpt_block = (
            "[当前页面内容摘录]（仅作页面背景参考；除非用户明确指代当前页面或本页内容，"
            "否则勿覆盖对话主线，跳转文章须先以工具核实真实编号）\n"
            f"{page_excerpt}"
        )
        return f"{header}\n{excerpt_block}" if header else excerpt_block
    return header


def build_ephemeral_prefix(ctx: RunContext) -> str:
    """Format compact per-turn runtime context (time, role, page, weather, UI, quota)."""
    current = (ctx.now or datetime.now(_SHANGHAI)).strftime("%Y-%m-%d %H:%M")
    parts = [f"时间: {current}", f"角色: {ctx.role.value}"]
    if ctx.uid > 0:
        parts.append(f"用户ID: {ctx.uid}")
    quota_part = _format_quota_part(dict(ctx.chat_quota) if ctx.chat_quota is not None else None)
    if quota_part:
        parts.append(quota_part)
    page_excerpt = _append_page_parts(
        dict(ctx.page_context) if ctx.page_context is not None else None,
        parts,
    )
    header = " | ".join(parts)
    if page_excerpt:
        return (
            f"[上下文: {header}]\n"
            "[当前页面内容摘录]（仅作页面背景参考；除非用户明确指代当前页面或本页内容，"
            "否则勿覆盖对话主线，跳转文章须先以工具核实真实编号）\n"
            f"{page_excerpt}"
        )
    return f"[上下文: {header}]"


def _decorate_multimodal_content(
    blocks: list[Any],
    prefix: str,
) -> list[Any]:
    updated = list(blocks)
    for idx, block in enumerate(updated):
        if isinstance(block, dict) and block.get("type") == "text":
            text = str(block.get("text") or "").strip()
            updated[idx] = {**block, "text": f"{prefix}\n\n{text}" if text else prefix}
            return updated
    return [{"type": "text", "text": prefix}, *updated]


def _append_multimodal_suffix(blocks: list[Any], suffix: str) -> list[Any]:
    updated = list(blocks)
    for idx in range(len(updated) - 1, -1, -1):
        block = updated[idx]
        if isinstance(block, dict) and block.get("type") == "text":
            text = str(block.get("text") or "").strip()
            updated[idx] = {**block, "text": f"{text}\n\n{suffix}" if text else suffix}
            return updated
    return [*updated, {"type": "text", "text": suffix}]


def _is_summarization_message(msg: AnyMessage) -> bool:
    extra = getattr(msg, "additional_kwargs", None)
    return isinstance(extra, dict) and extra.get("lc_source") == "summarization"


def _has_inline_image(msg: AnyMessage) -> bool:
    if not isinstance(msg, HumanMessage) or not isinstance(msg.content, list):
        return False
    return any(
        isinstance(block, dict) and block.get("type") in {"image_url", "image"}
        for block in msg.content
    )


def strip_stale_inline_images(
    messages: Sequence[AnyMessage],
    *,
    keep_recent_image_turns: int = _KEEP_RECENT_IMAGE_TURNS,
) -> list[AnyMessage]:
    """Replace inline base64 image blocks in older user turns with a compact placeholder.

    Prevents multi-MB base64 payloads persisted in checkpoints from being re-transmitted
    on every subsequent turn while keeping recent image turns intact for follow-up questions.
    """
    out = list(messages)
    image_indices = [idx for idx, msg in enumerate(out) if _has_inline_image(msg)]
    if len(image_indices) <= keep_recent_image_turns:
        return out
    stale_indices = set(image_indices[:-keep_recent_image_turns])
    for idx in stale_indices:
        msg = out[idx]
        if not isinstance(msg, HumanMessage) or not isinstance(msg.content, list):
            continue
        new_blocks: list[Any] = []
        replaced = False
        for block in msg.content:
            if isinstance(block, dict) and block.get("type") in {"image_url", "image"}:
                if not replaced:
                    new_blocks.append({"type": "text", "text": _STALE_IMAGE_PLACEHOLDER})
                    replaced = True
            else:
                new_blocks.append(block)
        out[idx] = msg.model_copy(update={"content": new_blocks})
    return out


def sanitize_model_messages(messages: Sequence[AnyMessage]) -> list[AnyMessage]:
    """Enforce strict `AIMessage(tool_calls) -> ToolMessage(s)` adjacency and unique call IDs.

    Guards against HTTP 400 provider rejections if a previous turn crashed mid-tool-loop
    or a checkpoint repair left orphaned/duplicate `ToolMessage`s.
    """
    cleaned: list[AnyMessage] = []
    idx = 0
    total = len(messages)
    while idx < total:
        msg = messages[idx]
        if isinstance(msg, ToolMessage):
            # Orphan ToolMessage with no immediately preceding AIMessage(tool_calls): drop it.
            idx += 1
            continue
        if isinstance(msg, AIMessage) and msg.tool_calls:
            expected_ids = [
                str(call.get("id") or "")
                for call in msg.tool_calls
                if str(call.get("id") or "")
            ]
            expected_set = set(expected_ids)
            cleaned.append(msg)
            seen_ids: set[str] = set()
            idx += 1
            while idx < total and isinstance(messages[idx], ToolMessage):
                tmsg = messages[idx]
                assert isinstance(tmsg, ToolMessage)
                cid = str(tmsg.tool_call_id or "")
                if cid and cid in expected_set and cid not in seen_ids:
                    cleaned.append(tmsg)
                    seen_ids.add(cid)
                idx += 1
            for call in msg.tool_calls:
                cid = str(call.get("id") or "")
                if cid and cid not in seen_ids:
                    cleaned.append(
                        ToolMessage(
                            content=_ABANDONED_TOOL_FALLBACK,
                            name=str(call.get("name") or ""),
                            tool_call_id=cid,
                            status="error",
                        )
                    )
                    seen_ids.add(cid)
            continue
        cleaned.append(msg)
        idx += 1
    return cleaned


def inject_ephemeral_context(
    messages: Sequence[AnyMessage],
    ctx: RunContext | None,
) -> list[AnyMessage]:
    """Attach ephemeral context only to the latest non-summary `HumanMessage`.

    - Never touches prior turns or `SummarizationMiddleware` summary messages.
    - Uses internal `additional_kwargs` markers instead of user-spoofable text prefixes.
    - When the latest `HumanMessage` already carries a persisted stable turn header,
      appends only volatile fields (quota / page_excerpt / weather) so turns without
      volatile fields stay byte-identical across turns (maximizing KV Prompt Cache hits).
    """
    out = list(messages)
    if ctx is None or not out:
        return out
    last_human_idx = -1
    for idx in range(len(out) - 1, -1, -1):
        if isinstance(out[idx], HumanMessage) and not _is_summarization_message(out[idx]):
            last_human_idx = idx
            break
    if last_human_idx < 0:
        return out
    target = out[last_human_idx]
    extra = dict(target.additional_kwargs) if isinstance(target.additional_kwargs, dict) else {}
    if extra.get("_ephemeral_injected"):
        return out
    has_stable = bool(extra.get("_stable_turn_header"))
    extra["_ephemeral_injected"] = True
    if has_stable:
        volatile = _build_volatile_ephemeral_block(ctx)
        if not volatile:
            return out
        if isinstance(target.content, str):
            body = f"{target.content.strip()}\n\n{volatile}" if target.content.strip() else volatile
            out[last_human_idx] = target.model_copy(
                update={"content": body, "additional_kwargs": extra}
            )
            return out
        if isinstance(target.content, list):
            out[last_human_idx] = target.model_copy(
                update={
                    "content": _append_multimodal_suffix(target.content, volatile),
                    "additional_kwargs": extra,
                }
            )
        return out
    prefix = build_ephemeral_prefix(ctx)
    if isinstance(target.content, str):
        body = f"{prefix}\n\n{target.content.strip()}" if target.content.strip() else prefix
        out[last_human_idx] = target.model_copy(
            update={"content": body, "additional_kwargs": extra}
        )
        return out
    if isinstance(target.content, list):
        decorated = _decorate_multimodal_content(target.content, prefix)
        out[last_human_idx] = target.model_copy(
            update={"content": decorated, "additional_kwargs": extra}
        )
    return out


class EphemeralContextMiddleware(AgentMiddleware[Any, RunContext]):
    """Sanitizes tool sequences, strips stale inline images, and injects ephemeral context."""

    @staticmethod
    def _prepare(
        messages: Sequence[AnyMessage],
        ctx: Any,
    ) -> list[AnyMessage]:
        prepared = sanitize_model_messages(messages)
        prepared = strip_stale_inline_images(prepared)
        if isinstance(ctx, RunContext):
            prepared = inject_ephemeral_context(prepared, ctx)
        return prepared

    def wrap_model_call(
        self,
        request: ModelRequest[RunContext],
        handler: Callable[[ModelRequest[RunContext]], ModelResponse[Any]],
    ) -> ModelResponse[Any]:
        ctx = request.runtime.context if request.runtime is not None else None
        updated = self._prepare(request.messages, ctx)
        return handler(request.override(messages=updated))

    async def awrap_model_call(
        self,
        request: ModelRequest[RunContext],
        handler: Callable[[ModelRequest[RunContext]], Awaitable[ModelResponse[Any]]],
    ) -> ModelResponse[Any]:
        ctx = request.runtime.context if request.runtime is not None else None
        updated = self._prepare(request.messages, ctx)
        return await handler(request.override(messages=updated))


def _scrub_tool_result(
    tool_name: str,
    result: ToolMessage | Command[Any],
) -> ToolMessage | Command[Any]:
    if not isinstance(result, ToolMessage):
        return result
    cleaned, count, rules = redact_tool_message(result, tool_name=tool_name)
    if count > 0:
        logger.warning(
            "[v2.redaction] tool=%s count=%d rules=%s",
            tool_name or result.name or "unknown",
            count,
            ",".join(rules),
        )
    return cleaned


class ToolCallIdMiddleware(AgentMiddleware[Any, RunContext]):
    """Exposes `tool_call_id` for Idempotency-Keys and redacts secrets in tool outputs."""

    def wrap_tool_call(
        self,
        request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], ToolMessage | Command[Any]],
    ) -> ToolMessage | Command[Any]:
        call_id = str(request.tool_call.get("id") or "").strip()
        tool_name = str(request.tool_call.get("name") or "").strip()
        token = _current_tool_call_id.set(call_id)
        try:
            return _scrub_tool_result(tool_name, handler(request))
        finally:
            _current_tool_call_id.reset(token)

    async def awrap_tool_call(
        self,
        request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], Awaitable[ToolMessage | Command[Any]]],
    ) -> ToolMessage | Command[Any]:
        call_id = str(request.tool_call.get("id") or "").strip()
        tool_name = str(request.tool_call.get("name") or "").strip()
        token = _current_tool_call_id.set(call_id)
        try:
            return _scrub_tool_result(tool_name, await handler(request))
        finally:
            _current_tool_call_id.reset(token)
