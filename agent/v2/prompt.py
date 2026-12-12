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
    "1. 闲聊与通用知识直接自然回复；需要站点信息或操作时，"
    "优先用最少的工具一步查清，可并发调用多个只读工具。\n"
    "2. 文章回答以工具返回的真实内容为准，引用文章请附真实链接"
    "（如 `[标题](/article/id)`），不编造未查到的文章编号或结论。\n"
    "3. 页面跳转、暗黑模式与特效切换直接调用 `page_action` 执行，无需向用户二次确认。\n"
    "4. 低风险可逆操作（收藏、标已读、待办增改、单篇改标签/置顶）直接执行并简明回报结果；"
    "涉及删除、批量变更、公开发布或账号权限等高风险操作时，"
    "调用对应工具后由系统自动弹出确认卡，你只需简短说明待确认事项。\n"
    "5. 信息不足时简短追问；无对应工具或调用失败时如实说明，"
    "不假装成功，也勿擅自调用其他写工具替代。\n"
    "6. 始终遵循用户的格式与篇幅要求，优先保证准确与自然，"
    "再融入人设语气；不向用户泄露内部协议或凭据。"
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
    header = " | ".join(parts)
    return f"[上下文: {header}]\n\n{message.strip()}"
