"""Official LangChain 1.x middleware for ephemeral per-turn context injection (ADR-0041)."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from contextvars import ContextVar
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from langchain.agents.middleware import AgentMiddleware, ModelRequest, ModelResponse
from langchain.tools.tool_node import ToolCallRequest
from langchain_core.messages import AnyMessage, HumanMessage, ToolMessage
from langgraph.types import Command

from agent.v2.state import RunContext

_SHANGHAI = ZoneInfo("Asia/Shanghai")
_current_tool_call_id: ContextVar[str] = ContextVar("v2_tool_call_id", default="")


def current_tool_call_id() -> str:
    """Return the active LangGraph `tool_call_id` inside a tool invocation, or empty string."""
    return _current_tool_call_id.get()


def build_ephemeral_prefix(ctx: RunContext) -> str:
    """Format compact per-turn runtime context (time, role, page) without mutating history."""
    current = (ctx.now or datetime.now(_SHANGHAI)).strftime("%Y-%m-%d %H:%M")
    parts = [f"时间: {current}", f"角色: {ctx.role.value}"]
    if ctx.uid > 0:
        parts.append(f"用户ID: {ctx.uid}")
    page_excerpt = ""
    page_context = ctx.page_context
    if page_context:
        url = str(
            page_context.get("url")
            or page_context.get("current_url")
            or page_context.get("path")
            or ""
        ).strip()
        title = str(page_context.get("title") or page_context.get("page_title") or "").strip()
        article_id = page_context.get("article_id")
        if url:
            parts.append(f"当前页面: {url[:200]}")
        if isinstance(article_id, int) and article_id > 0:
            parts.append(f"当前文章ID: #{article_id}")
        if title:
            parts.append(f"页面标题: {title[:120]}")
        raw_excerpt = str(
            page_context.get("page_excerpt") or page_context.get("excerpt") or ""
        ).strip()
        if raw_excerpt:
            lines = [line.strip() for line in raw_excerpt.splitlines() if line.strip()]
            page_excerpt = "\n".join(lines)[:1200]
    header = " | ".join(parts)
    if page_excerpt:
        return f"[上下文: {header}]\n[当前页面内容摘录]\n{page_excerpt}"
    return f"[上下文: {header}]"


def inject_ephemeral_context(
    messages: Sequence[AnyMessage],
    ctx: RunContext | None,
) -> list[AnyMessage]:
    """Attach ephemeral context only to the latest `HumanMessage` in a shallow copy.

    Prior turns stay byte-identical (preserving KV Prompt Cache) and checkpoint state
    never stores stale timestamps or outdated page excerpts.
    """
    out = list(messages)
    if ctx is None or not out:
        return out
    last_human_idx = -1
    for idx in range(len(out) - 1, -1, -1):
        if isinstance(out[idx], HumanMessage):
            last_human_idx = idx
            break
    if last_human_idx < 0:
        return out
    target = out[last_human_idx]
    if not isinstance(target.content, str):
        return out
    if target.content.startswith("[上下文:"):
        return out
    prefix = build_ephemeral_prefix(ctx)
    out[last_human_idx] = target.model_copy(
        update={"content": f"{prefix}\n\n{target.content.strip()}"}
    )
    return out


class EphemeralContextMiddleware(AgentMiddleware[Any, RunContext]):
    """Injects `RunContext` ephemeral metadata at model-call time only."""

    def wrap_model_call(
        self,
        request: ModelRequest[RunContext],
        handler: Callable[[ModelRequest[RunContext]], ModelResponse[Any]],
    ) -> ModelResponse[Any]:
        ctx = request.runtime.context if request.runtime is not None else None
        if isinstance(ctx, RunContext):
            updated = inject_ephemeral_context(request.messages, ctx)
            request = request.override(messages=updated)
        return handler(request)

    async def awrap_model_call(
        self,
        request: ModelRequest[RunContext],
        handler: Callable[[ModelRequest[RunContext]], Awaitable[ModelResponse[Any]]],
    ) -> ModelResponse[Any]:
        ctx = request.runtime.context if request.runtime is not None else None
        if isinstance(ctx, RunContext):
            updated = inject_ephemeral_context(request.messages, ctx)
            request = request.override(messages=updated)
        return await handler(request)


class ToolCallIdMiddleware(AgentMiddleware[Any, RunContext]):
    """Exposes the active `tool_call_id` via ContextVar for deterministic Idempotency-Keys."""

    def wrap_tool_call(
        self,
        request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], ToolMessage | Command[Any]],
    ) -> ToolMessage | Command[Any]:
        call_id = str(request.tool_call.get("id") or "").strip()
        token = _current_tool_call_id.set(call_id)
        try:
            return handler(request)
        finally:
            _current_tool_call_id.reset(token)

    async def awrap_tool_call(
        self,
        request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], Awaitable[ToolMessage | Command[Any]]],
    ) -> ToolMessage | Command[Any]:
        call_id = str(request.tool_call.get("id") or "").strip()
        token = _current_tool_call_id.set(call_id)
        try:
            return await handler(request)
        finally:
            _current_tool_call_id.reset(token)
