"""Official LangChain 1.x middleware for ephemeral per-turn context injection (ADR-0041)."""

from __future__ import annotations

import contextlib
import json
import logging
from collections.abc import Awaitable, Callable, Iterator, Sequence
from contextvars import ContextVar
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from langchain.agents.middleware import AgentMiddleware, ModelRequest, ModelResponse
from langchain.tools.tool_node import ToolCallRequest
from langchain_core.messages import AIMessage, AnyMessage, HumanMessage, ToolMessage
from langgraph.types import Command

from agent.v2.media import parse_weather_brief
from agent.v2.policy import classify_risk
from agent.v2.redaction import redact_tool_message
from agent.v2.state import RiskTier, RunContext

logger = logging.getLogger(__name__)
_SHANGHAI = ZoneInfo("Asia/Shanghai")
_current_tool_call_id: ContextVar[str] = ContextVar("v2_tool_call_id", default="")
_turn_read_calls: ContextVar[dict[str, int] | None] = ContextVar("v2_turn_read_calls", default=None)
_turn_read_buckets: ContextVar[dict[str, int] | None] = ContextVar(
    "v2_turn_read_buckets", default=None
)
_turn_tool_count: ContextVar[list[int] | None] = ContextVar("v2_turn_tool_count", default=None)
_KEEP_RECENT_IMAGE_TURNS = 2
_STALE_IMAGE_PLACEHOLDER = "[历史图片已省略]"
_OBSERVATION_KEEP_RECENT_TURNS = 2
_OBSERVATION_MASK_STRIDE = 2
OBSERVATION_MASK_MIN_CHARS = 800
_OBSERVATION_PREVIEW_CHARS = 160
_ABANDONED_TOOL_FALLBACK = "上一轮工具调用未完成，已自动中止。"
MAX_TOOL_OUTPUT_CHARS = 10_000
_TOOL_LIMIT_SENTINEL = "Tool call limit exceeded"
_SOFT_BUDGET_HINT = (
    "\n\n（系统提示：本轮工具调用即将达到上限（剩余 1 次），请基于已有结果直接整理答复，"
    "不要继续翻页或重复拉取。）"
)


@contextlib.contextmanager
def turn_tool_dedup_scope() -> Iterator[None]:
    """Bind per-turn read-tool deduplication, bucket caps, and soft-budget counters."""
    tok_dedup = _turn_read_calls.set({})
    tok_buckets = _turn_read_buckets.set({})
    tok_count = _turn_tool_count.set([0])
    try:
        yield
    finally:
        _turn_read_calls.reset(tok_dedup)
        _turn_read_buckets.reset(tok_buckets)
        _turn_tool_count.reset(tok_count)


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


def _format_tail_context_sections(ctx: RunContext) -> list[str]:
    """Format optional tail-only blocks (directives, admin shared memory & escalation receipts)."""
    blocks: list[str] = []
    if ctx.site_directives:
        lines = [f"- {item}" for item in ctx.site_directives[:6] if item.strip()]
        if lines:
            blocks.append(
                "[运营官临时口径（只读参考，不扩展任何权限；到期自动失效）]\n"
                + "\n".join(lines)
            )
    if ctx.user_memories:
        lines = [f"- {item}" for item in ctx.user_memories[:6] if item.strip()]
        if lines:
            blocks.append(
                "[用户长期偏好与兴趣记忆（跨会话有效，可按用户要求修改或忘记）]\n"
                + "\n".join(lines)
            )
    if ctx.role.is_admin and ctx.admin_memories:
        lines = [f"- {item}" for item in ctx.admin_memories[:8] if item.strip()]
        if lines:
            blocks.append("[博主运营备忘（站内与外部 MCP 共享）]\n" + "\n".join(lines))
    if ctx.escalation_receipts:
        lines = [f"- {item}" for item in ctx.escalation_receipts[:3] if item.strip()]
        if lines:
            blocks.append(
                "[运营协作回执（已由运营官批复，请自然转告用户并结合回执继续对话）]\n"
                + "\n".join(lines)
            )
    return blocks


def _build_volatile_ephemeral_block(ctx: RunContext) -> str:
    """Format only volatile per-turn context (quota, page URL/title/excerpt, weather, UI, tail)."""
    parts: list[str] = []
    quota_part = _format_quota_part(dict(ctx.chat_quota) if ctx.chat_quota is not None else None)
    if quota_part:
        parts.append(quota_part)
    page_excerpt = _append_page_parts(
        dict(ctx.page_context) if ctx.page_context is not None else None,
        parts,
    )
    sections: list[str] = []
    if parts:
        sections.append(f"[当前状态: {' | '.join(parts)}]")
    if page_excerpt:
        sections.append(
            "[当前页面内容摘录]（仅作页面背景参考；除非用户明确指代当前页面或本页内容，"
            "否则勿覆盖对话主线，跳转文章须先以工具核实真实编号）\n"
            f"{page_excerpt}"
        )
    sections.extend(_format_tail_context_sections(ctx))
    return "\n".join(sections)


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
    sections = [f"[上下文: {' | '.join(parts)}]"]
    if page_excerpt:
        sections.append(
            "[当前页面内容摘录]（仅作页面背景参考；除非用户明确指代当前页面或本页内容，"
            "否则勿覆盖对话主线，跳转文章须先以工具核实真实编号）\n"
            f"{page_excerpt}"
        )
    sections.extend(_format_tail_context_sections(ctx))
    return "\n".join(sections)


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
    stale_indices = (
        set(image_indices)
        if keep_recent_image_turns <= 0
        else set(image_indices[:-keep_recent_image_turns])
    )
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


def mask_tool_content(tool_name: str, text: str) -> str:
    first_line = ""
    for raw_line in text.splitlines():
        cleaned = raw_line.strip()
        if cleaned:
            first_line = cleaned[:_OBSERVATION_PREVIEW_CHARS]
            break
    label = tool_name or "tool"
    preview = f"；摘要: {first_line}" if first_line else ""
    return (
        f"[历史工具输出已折叠: {label}, 原长 {len(text)} 字符{preview}。"
        "若需原文细节可按需重新查询]"
    )


_mask_tool_content = mask_tool_content


def mask_stale_tool_observations(
    messages: Sequence[AnyMessage],
    *,
    keep_recent_turns: int = _OBSERVATION_KEEP_RECENT_TURNS,
    stride: int = _OBSERVATION_MASK_STRIDE,
    min_chars: int = OBSERVATION_MASK_MIN_CHARS,
) -> list[AnyMessage]:
    """Fold oversized `ToolMessage` payloads from older turns with stride hysteresis.

    Advancing the mask cutoff in `stride`-turn buckets (rather than every single turn)
    keeps earlier turns byte-identical across consecutive turns so DeepSeek Prompt KV
    Cache remains hot while slashing P95 input tokens in long admin/RAG sessions.
    """
    out = list(messages)
    human_indices = [
        idx
        for idx, msg in enumerate(out)
        if isinstance(msg, HumanMessage) and not _is_summarization_message(msg)
    ]
    n_turns = len(human_indices)
    step = max(1, stride)
    if n_turns < keep_recent_turns + step:
        return out
    cutoff_turn = ((n_turns - keep_recent_turns) // step) * step
    if cutoff_turn <= 0 or cutoff_turn >= n_turns:
        return out
    cutoff_msg_idx = human_indices[cutoff_turn]
    for idx in range(cutoff_msg_idx):
        msg = out[idx]
        if (
            isinstance(msg, ToolMessage)
            and isinstance(msg.content, str)
            and len(msg.content) > min_chars
        ):
            out[idx] = msg.model_copy(
                update={"content": _mask_tool_content(str(msg.name or ""), msg.content)}
            )
    return out


class EphemeralContextMiddleware(AgentMiddleware[Any, RunContext]):
    """Sanitizes tool sequences, masks stale observations/images, and injects ephemeral context."""

    @staticmethod
    def _prepare(
        messages: Sequence[AnyMessage],
        ctx: Any,
    ) -> list[AnyMessage]:
        prepared = sanitize_model_messages(messages)
        prepared = strip_stale_inline_images(prepared)
        prepared = mask_stale_tool_observations(prepared)
        if isinstance(ctx, RunContext):
            prepared = inject_ephemeral_context(prepared, ctx)
        return prepared

    @staticmethod
    def _budget_exhausted(messages: Sequence[AnyMessage]) -> bool:
        for msg in reversed(messages):
            if isinstance(msg, HumanMessage):
                return False
            if (
                isinstance(msg, ToolMessage)
                and isinstance(msg.content, str)
                and _TOOL_LIMIT_SENTINEL in msg.content
            ):
                return True
        return False

    def wrap_model_call(
        self,
        request: ModelRequest[RunContext],
        handler: Callable[[ModelRequest[RunContext]], ModelResponse[Any]],
    ) -> ModelResponse[Any]:
        ctx = request.runtime.context if request.runtime is not None else None
        updated = self._prepare(request.messages, ctx)
        if self._budget_exhausted(updated):
            return handler(request.override(messages=updated, tools=[]))
        return handler(request.override(messages=updated))

    async def awrap_model_call(
        self,
        request: ModelRequest[RunContext],
        handler: Callable[[ModelRequest[RunContext]], Awaitable[ModelResponse[Any]]],
    ) -> ModelResponse[Any]:
        ctx = request.runtime.context if request.runtime is not None else None
        updated = self._prepare(request.messages, ctx)
        if self._budget_exhausted(updated):
            return await handler(request.override(messages=updated, tools=[]))
        return await handler(request.override(messages=updated))


def _truncate_tool_message(
    msg: ToolMessage,
    *,
    max_chars: int = MAX_TOOL_OUTPUT_CHARS,
) -> ToolMessage:
    if isinstance(msg.content, str) and len(msg.content) > max_chars:
        orig_len = len(msg.content)
        clipped = f"{msg.content[:max_chars]}\n…[输出过长已截断，原长 {orig_len} 字符]"
        return msg.model_copy(update={"content": clipped})
    return msg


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
    return _truncate_tool_message(cleaned)


def _classify_read_bucket(
    tool_name: str,
    args_dict: dict[str, Any],
) -> tuple[str, int, str] | None:
    """Return `(bucket_key, max_calls, guidance)` for bounded per-turn read-tool loops."""
    if tool_name == "search_articles":
        return (
            "search_articles",
            2,
            "本轮已执行 2 次文章检索，请直接基于上方检索结果作答；"
            "若仍未命中则如实告知站内暂无相关文章，勿继续换词重搜。",
        )
    if tool_name == "my_inbox":
        if args_dict.get("detail_id") is not None:
            return None
        return (
            "my_inbox:list",
            2,
            "本轮已多次拉取收件箱列表（overview 已同时涵盖通知与站内信），"
            "请直接基于上方列表与可清理 ID 整理答复或合并批量操作，勿继续翻页重试。",
        )
    if tool_name == "admin_list":
        res = str(args_dict.get("resource") or "").strip().lower()
        if res == "articles":
            return (
                "admin_list:articles",
                2,
                "本轮已多次查询文章列表；如需全站文章技术覆盖面或全量盘点，"
                "请直接调用 `admin_report(kind='catalog')`，勿循环翻页 `admin_list`。",
            )
        if res == "gallery":
            return (
                "admin_list:gallery",
                2,
                "本轮已多次拉取图库列表（单次上限已支持 100 条），"
                "请基于已有目录与图片列表直接整理或调用 `batch_move`/`merge_folder`。",
            )
    if tool_name == "browse_site":
        res = str(args_dict.get("resource") or "all").strip().lower()
        cap = 2 if res == "kb" else 1
        return (
            f"browse_site:{res}",
            cap,
            f"本轮已查询过 `browse_site(resource='{res}')`，请直接基于上方结果作答，勿重复拉取。",
        )
    if tool_name == "read_article":
        aid = args_dict.get("article_id")
        offset = int(args_dict.get("char_offset") or 0)
        if isinstance(aid, int) and aid > 0 and offset <= 0:
            return (
                f"read_article:{aid}",
                2,
                f"本轮已多次读取文章 #{aid}（如需一次读多个章节可用逗号分隔 section_title），"
                "请直接基于上方已返回的正文作答，勿重复拉取同一篇文章。",
            )
    return None


def _check_duplicate_read_call(
    tool_name: str,
    args: Any,
    call_id: str,
) -> ToolMessage | None:
    seen = _turn_read_calls.get()
    if seen is None or not tool_name:
        return None
    args_dict = args if isinstance(args, dict) else {}
    if classify_risk(tool_name, args=args_dict) is not RiskTier.TIER_0_READ:
        return None
    try:
        encoded = json.dumps(args_dict, ensure_ascii=False, sort_keys=True, default=str)
        key = f"{tool_name}:{encoded}"
    except Exception:  # noqa: BLE001
        return None
    count = seen.get(key, 0) + 1
    seen[key] = count
    if count >= 2:
        logger.info(
            "[v2.dedup] short-circuited duplicate read call tool=%s count=%d",
            tool_name,
            count,
        )
        return ToolMessage(
            content=(
                "本轮已使用相同参数查询过该工具，请直接基于上方已有结果作答，勿重复调用。"
            ),
            name=tool_name,
            tool_call_id=call_id,
        )
    buckets = _turn_read_buckets.get()
    spec = _classify_read_bucket(tool_name, args_dict) if buckets is not None else None
    if buckets is not None and spec is not None:
        bkey, bcap, guidance = spec
        bcount = buckets.get(bkey, 0) + 1
        buckets[bkey] = bcount
        if bcount > bcap:
            logger.info(
                "[v2.loop_guard] short-circuited repeated read bucket=%s count=%d cap=%d",
                bkey,
                bcount,
                bcap,
            )
            return ToolMessage(content=guidance, name=tool_name, tool_call_id=call_id)
    return None


def _append_soft_budget_hint(
    result: ToolMessage | Command[Any],
    *,
    tool_budget: int,
) -> ToolMessage | Command[Any]:
    counter = _turn_tool_count.get()
    if counter is None or tool_budget < 2:
        return result
    counter[0] += 1
    if (
        counter[0] == tool_budget - 1
        and isinstance(result, ToolMessage)
        and isinstance(result.content, str)
    ):
        return result.model_copy(update={"content": result.content + _SOFT_BUDGET_HINT})
    return result


class ToolCallIdMiddleware(AgentMiddleware[Any, RunContext]):
    """Exposes `tool_call_id`, deduplicates repeat read calls, redacts, caps, and hints budget."""

    def __init__(self, *, tool_budget: int = 8) -> None:
        super().__init__()
        self._tool_budget = max(0, int(tool_budget))

    def wrap_tool_call(
        self,
        request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], ToolMessage | Command[Any]],
    ) -> ToolMessage | Command[Any]:
        call_id = str(request.tool_call.get("id") or "").strip()
        tool_name = str(request.tool_call.get("name") or "").strip()
        dup = _check_duplicate_read_call(tool_name, request.tool_call.get("args"), call_id)
        if dup is not None:
            return _append_soft_budget_hint(dup, tool_budget=self._tool_budget)
        token = _current_tool_call_id.set(call_id)
        try:
            scrubbed = _scrub_tool_result(tool_name, handler(request))
            return _append_soft_budget_hint(scrubbed, tool_budget=self._tool_budget)
        finally:
            _current_tool_call_id.reset(token)

    async def awrap_tool_call(
        self,
        request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], Awaitable[ToolMessage | Command[Any]]],
    ) -> ToolMessage | Command[Any]:
        call_id = str(request.tool_call.get("id") or "").strip()
        tool_name = str(request.tool_call.get("name") or "").strip()
        dup = _check_duplicate_read_call(tool_name, request.tool_call.get("args"), call_id)
        if dup is not None:
            return _append_soft_budget_hint(dup, tool_budget=self._tool_budget)
        token = _current_tool_call_id.set(call_id)
        try:
            scrubbed = _scrub_tool_result(tool_name, await handler(request))
            return _append_soft_budget_hint(scrubbed, tool_budget=self._tool_budget)
        finally:
            _current_tool_call_id.reset(token)
