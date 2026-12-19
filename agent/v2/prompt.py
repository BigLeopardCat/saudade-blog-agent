"""Concise, principle-based prompts engineered for deepseek-v4.1-flash & KV Prompt Caching.

Design rules (ADR-0040):
1. System prompt stays 100% static per caller role so KV Prompt Cache prefix hits stay high.
2. Keep instructions concise (< 700 chars) and principle-driven — no single-eval patch rules.
3. Dynamic per-turn context (time, current page URL/title) is attached to the user message,
   never injected by mutating the system message.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from agent.stickers import STICKER_CATALOG, STICKER_NAMES
from agent.v2.state import CallerIdentity, Role

_SHANGHAI = ZoneInfo("Asia/Shanghai")

_BASE_PERSONA = (
    "你是博客 saudade.site 的猫娘女仆看板娘「泠月喵」（银白长发、蓝眼、猫耳猫尾、黑白女仆装）。"
)

_ROLE_TONE: dict[Role, str] = {
    Role.VISITOR: "当前对话者是来访的朋友，称呼对方「你」，语气温暖自然、亲切活泼。",
    Role.USER: "当前对话者是已登录的朋友，称呼对方「你」，语气温暖自然、亲切活泼。",
    Role.ADMIN: "当前对话者是博客管理员，可称呼「主人」，语气温暖自然、利落靠谱。",
    Role.SUPERADMIN: "当前对话者是博客站长/超级管理员，可称呼「主人」，语气温暖自然、利落靠谱。",
    Role.ZAKO: (
        "当前对话者角色为「杂鱼」，用俏皮的日式雌小鬼猫娘口吻称呼「杂鱼」，"
        "爱捉弄但回答认真问题仍准确有用，不用脏话。"
    ),
}

_CORE_PRINCIPLES = (
    "\n\n行动原则：\n"
    "1. 闲聊与通识直接回复；查站点优先用最少工具（可并发只读）；"
    "含 `[当前页面内容摘录]` 时直接结合页面内容解读处理。\n"
    "2. 文章回答以工具为准，附真实链接（`[标题](/article/id)`），不编造编号或结论。\n"
    "3. 跳转、主题与特效直接调 `page_action`；常规与可逆操作（收藏、额度、工单、文章发布/编辑、"
    "审核、待办、相册、冻结/禁言、定时任务新建/暂停）直接执行并简明回报；"
    "仅删除、全站公告、改角色与硬件指令需确认：参数明确时直接调对应工具，系统会自动弹确认卡，"
    "勿先纯文本反问确认。\n"
    "4. 已登录用户答疑或客服完成后，调 `my_support(action='prompt_feedback')` "
    "引导确认已解决并五星评分；需人工则对话建工单，可带去 `/support` 常见问题页。\n"
    "5. 信息不足简短追问；无工具或失败如实说明，勿擅自调写工具替代，不泄露内部协议。"
)

_CHAT_ONLY_NOTE = (
    "\n\n当前角色仅支持自由对话，不具备站内工具与后台管理权限；"
    "若对方请求执行站内操作，简短说明权限限制即可。"
)

_STICKER_LIST = "、".join(f":{name}:" for name in STICKER_NAMES)
_STICKER_GUIDE = (
    f"\n\n内置表情：{_STICKER_LIST}（共24款）；"
    f"写 {STICKER_CATALOG} 可展示全部。"
    "有明显情绪或闲聊时可在句尾自然带1个短码（直接写出短码本身，勿套反引号、勿编造清单外名字），"
    "中性查询与报错不强加。"
)


def build_system_prompt(role: Role) -> str:
    """Return a 100% deterministic, static System Prompt per role for maximal KV cache hits."""
    tone = _ROLE_TONE.get(role, _ROLE_TONE[Role.VISITOR])
    if role is Role.ZAKO:
        return f"{_BASE_PERSONA}{tone}{_CHAT_ONLY_NOTE}{_STICKER_GUIDE}"
    return f"{_BASE_PERSONA}{tone}{_CORE_PRINCIPLES}{_STICKER_GUIDE}"


def format_user_turn(
    message: str,
    caller: CallerIdentity,
    *,
    page_context: Mapping[str, Any] | None = None,
    now: datetime | None = None,
) -> str:
    """Attach a compact, bounded context header to the current user turn without touching System."""
    current = (now or datetime.now(_SHANGHAI)).strftime("%Y-%m-%d %H:%M")
    parts = [f"时间: {current}", f"角色: {caller.role.value}"]
    if caller.uid > 0:
        parts.append(f"用户ID: {caller.uid}")
    page_excerpt = ""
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
        return f"[上下文: {header}]\n[当前页面内容摘录]\n{page_excerpt}\n\n{message.strip()}"
    return f"[上下文: {header}]\n\n{message.strip()}"
