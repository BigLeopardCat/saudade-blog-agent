"""Personal authenticated user tools (`/api/v1/me/*`): Tier 0 reads + Tier 1/2 actions."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import time
import uuid
from typing import Any, Literal

import httpx
from langchain_core.runnables import RunnableConfig
from langchain_core.tools import BaseTool, StructuredTool
from pydantic import BaseModel, Field

from agent.v2.client import BlogV1Client, _host_base_url
from agent.v2.memory import (
    UserMemoryStore,
    parse_forget_spec,
    parse_memory_spec,
)
from agent.v2.middleware import current_tool_call_id
from agent.v2.redaction import redact_secrets
from agent.v2.runs.settler import sign_internal_body
from agent.v2.state import current_run_context, resolve_caller_uid
from config.settings import settings


def _sanitize_key_part(raw: str) -> str:
    cleaned = "".join(ch if ch.isalnum() or ch in "-_:" else "_" for ch in raw.strip())
    return cleaned[:64]


def make_idempotency_key(
    config: RunnableConfig | None,
    action: str,
    *,
    payload: Any = None,
) -> str:
    """Create a deterministic ASCII Idempotency-Key (8..128 chars).

    Prefers the active LangGraph `tool_call_id` (stable across HITL resume and retries),
    falling back to checkpoint/step hashing for direct unit-test calls outside a graph.
    """
    call_id = current_tool_call_id()
    if call_id:
        return f"v2-{_sanitize_key_part(action)}-{_sanitize_key_part(call_id)}"[:120]
    cfg = config or {}
    configurable = cfg.get("configurable") or {}
    metadata = cfg.get("metadata") or {}
    thread_id = str(configurable.get("thread_id") or "direct")
    ckpt_map = configurable.get("checkpoint_map")
    checkpoint_id = (
        str(ckpt_map.get("") or "")
        if isinstance(ckpt_map, dict)
        else str(configurable.get("checkpoint_id") or "")
    )
    step = metadata.get("langgraph_step") if isinstance(metadata, dict) else None
    if checkpoint_id or step is not None:
        canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)
        seed = f"{thread_id}|{checkpoint_id}|{step}|{action}|{canonical}"
        digest = hashlib.sha256(seed.encode("utf-8")).hexdigest()[:16]
        return f"v2-{thread_id}-{action}-{digest}"[:120]
    token = f"v2-{thread_id}-{action}-{uuid.uuid4().hex[:12]}"
    return token[:120]


class MyInboxArgs(BaseModel):
    kind: Literal["overview", "notifications", "messages"] = Field(
        default="overview", description="类别"
    )
    unread_only: bool = Field(default=True, description="仅未读")
    important_only: bool = Field(default=False, description="仅重要")
    notice_type: Literal["", "announcement", "notice"] = Field(default="", description="通知型")
    query: str = Field(default="", description="词")
    page: int = Field(default=1, ge=1, le=1000, description="页")
    limit: int = Field(default=25, ge=1, le=100, description="条数")
    detail_id: int | None = Field(default=None, gt=0, description="详情ID")


class MyActivityArgs(BaseModel):
    kind: Literal["favorites", "guestbook", "quota", "fishing", "memory", "all"] = Field(
        default="favorites", description="类型。"
    )
    limit: int = Field(default=20, ge=1, le=50, description="条数。")


class MyActionArgs(BaseModel):
    action: Literal[
        "favorite",
        "unfavorite",
        "mark_notifications_read",
        "mark_notifications_unread",
        "mark_notifications_important",
        "unmark_notifications_important",
        "mark_messages_read",
        "mark_messages_unread",
        "mark_messages_important",
        "unmark_messages_important",
        "apply_quota",
        "grant_fishing_bait",
        "save_memory",
        "forget_memory",
    ] = Field(
        ...,
        description="收藏/标已读未读重要/申额度/赏鱼饵/记忘长期偏好。",
    )
    ids: list[int] = Field(default_factory=list, description="目标ID或鱼饵数。")
    folder: Literal["inbox", "outbox"] = Field(default="inbox", description="目录。")
    reason: str = Field(default="", description="备注或记忆(ns:key=内容)。")


class MyDeleteNotificationsArgs(BaseModel):
    ids: list[int] = Field(..., min_length=1, max_length=100, description="通知ID(≤100)。")
    include_important: bool = Field(default=False, description="是否含重要条目。")


class MyDeleteMessagesArgs(BaseModel):
    ids: list[int] = Field(..., min_length=1, max_length=100, description="站内信ID(≤100)。")
    folder: Literal["inbox", "outbox"] = Field(default="inbox", description="inbox/outbox。")
    include_important: bool = Field(default=False, description="是否含重要信件。")


class MySupportArgs(BaseModel):
    action: Literal[
        "list",
        "detail",
        "open",
        "reply",
        "escalate",
        "resolve_and_rate",
        "prompt_feedback",
    ] = Field(
        ...,
        description="list/detail/open/reply/escalate/resolve_and_rate/prompt_feedback(完结后再弹评分卡)。",
    )
    case_id: int | None = Field(default=None, gt=0, description="工单ID。")
    kind: Literal["question", "ticket"] = Field(default="question", description="question/ticket。")
    category: str = Field(default="", description="扩展工单分类。")
    subject: str = Field(default="", description="工单主题。")
    body: str = Field(default="", description="正文或回复。")
    status: str = Field(default="", description="waiting_staff/waiting_user/resolved。")
    rating: int | None = Field(default=None, ge=1, le=5, description="1-5星评分。")
    rating_comment: str = Field(default="", description="评价文字(≤500字)。")


_FISH_LABELS: dict[str, str] = {
    "sardine": "银背小鱼",
    "mackerel": "秋刀鱼",
    "salmon": "胖三文鱼",
    "koi": "绯红锦鲤",
    "golden_tuna": "黄金金枪鱼",
    "crab": "霸道大螃蟹",
    "boot": "旧皮靴",
    "can": "空易拉罐",
    "sign_404": "404 漂流路牌",
}


async def _fetch_fishing_summary(
    client: BlogV1Client,
    *,
    config: RunnableConfig | None = None,
) -> str:
    me_res = await client.get("/api/v1/me/fishing", config=config)
    if not me_res.ok or not isinstance(me_res.data, dict):
        return f"暂时无法读取钓鱼记录：{me_res.error_message or '请确认已登录'}"
    d = me_res.data
    bait = int(d.get("bait_count", 0))
    bait_cap = int(d.get("bait_cap", 25))
    inv_total = int(d.get("inventory_total", 0))
    stolen_total = int(d.get("stolen_total", 0))
    lifetime_stolen = int(d.get("lifetime_stolen", 0))
    crab_pinches = int(d.get("crab_pinches", 0))
    raw_discovered = d.get("discovered_ids")
    discovered: list[Any] = raw_discovered if isinstance(raw_discovered, list) else []
    raw_inv = d.get("inventory_counts")
    inv_map: dict[str, Any] = raw_inv if isinstance(raw_inv, dict) else {}
    raw_stolen = d.get("stolen_counts")
    stolen_map: dict[str, Any] = raw_stolen if isinstance(raw_stolen, dict) else {}

    inv_detail = (
        "、".join(f"{_FISH_LABELS.get(k, k)}×{v}" for k, v in inv_map.items() if v) or "暂无"
    )
    stolen_detail = (
        "、".join(f"{_FISH_LABELS.get(k, k)}×{v}" for k, v in stolen_map.items() if v) or "暂无"
    )
    lines = [
        "### 我的钓鱼档案",
        f"- **剩余鱼饵**：{bait} / {bait_cap}（每日刷新 20，上限 25）",
        f"- **用户背包拥有**：{inv_total} 条（{inv_detail}）",
        (
            f"- **被泠月喵顺走**：当前囤货 {stolen_total} 条（{stolen_detail}），"
            f"历史累计 {lifetime_stolen} 条"
        ),
        f"- **螃蟹夹哭复仇**：{crab_pinches} 次 ｜ **已解锁图鉴**：{len(discovered)} / 9",
    ]
    lb_res = await client.get(
        "/api/v1/public/fishing/leaderboard",
        params={"sort": "inventory", "limit": 5},
        config=config,
    )
    if lb_res.ok and isinstance(lb_res.data, dict):
        items = lb_res.data.get("items") or []
        if items:
            lines.append("\n### 全站背包榜 Top 5")
            for row in items[:5]:
                lines.append(
                    f"{row.get('rank')}. {row.get('nickname')} — "
                    f"背包 {row.get('inventory_total')} 条 / "
                    f"被抢 {row.get('lifetime_stolen')} 条 / "
                    f"螃蟹 {row.get('crab_pinches')} 次"
                )
    return "\n".join(lines)


async def _grant_fishing_bait(
    *,
    amount: int,
    reason: str = "",
) -> tuple[str, dict[str, Any]]:
    ctx = current_run_context()
    uid = ctx.uid if ctx and ctx.uid else 0
    if uid <= 0:
        return "只有已登录账号才能领取鱼饵哦（访客模式鱼饵仅在本地生效）。", {}
    secret = settings.run_settle_secret.strip()
    if not secret:
        return "鱼饵发放通道尚未配置内部签名密钥，暂时无法发放。", {}

    req_amount = max(1, min(25, int(amount)))
    payload = json.dumps(
        {
            "user_id": uid,
            "amount": req_amount,
            "reason": (reason or "泠月喵心情好赏赐的鱼饵").strip()[:120],
        },
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    ts = str(int(time.time()))
    sig = sign_internal_body(payload, secret=secret, timestamp=ts)
    url = f"{_host_base_url().rstrip('/')}/api/v1/internal/fishing/grant-bait"
    try:
        async with httpx.AsyncClient(timeout=6.0, trust_env=False) as http_client:
            resp = await http_client.post(
                url,
                content=payload,
                headers={
                    "Content-Type": "application/json",
                    "X-Internal-Timestamp": ts,
                    "X-Internal-Signature": sig,
                },
            )
    except Exception as exc:  # noqa: BLE001
        return f"发鱼饵请求失败：{exc}", {}

    try:
        body = resp.json()
    except Exception:  # noqa: BLE001
        body = {}
    if resp.status_code >= 400 or not isinstance(body.get("data"), dict):
        err_msg = (
            body.get("error", {}).get("message")
            if isinstance(body.get("error"), dict)
            else f"HTTP {resp.status_code}"
        )
        return f"发鱼饵失败：{err_msg}", {}

    result = body["data"]
    granted = int(result.get("granted", 0))
    bait_count = int(result.get("bait_count", 0))
    bait_cap = int(result.get("bait_cap", 25))
    artifact = {"client_action": {"action": "fishing", "op": "bait_updated", "bait_updated": True}}
    if granted <= 0:
        return f"对方鱼饵已经满仓啦（{bait_count}/{bait_cap}），不需要再补啦！", artifact
    return f"已成功发放 {granted} 个鱼饵！当前鱼饵：{bait_count}/{bait_cap}。", artifact


class RequestOperatorDecisionArgs(BaseModel):
    category: str = Field(
        ...,
        min_length=1,
        max_length=48,
        description=(
            "协作申请分类：quota_adjust（额度调整）、content_correction（文章纠错）、"
            "bug_report（站点或助手故障）、access_request（扩展服务/权限申请）、"
            "other（其他），或扩展 FAQ 中标注的 category。"
        ),
    )
    summary: str = Field(
        ...,
        min_length=4,
        max_length=400,
        description="客观简洁的诉求与背景摘要（勿包含敏感凭证）。",
    )
    requested_action: str = Field(
        ...,
        min_length=2,
        max_length=120,
        description="期望运营官批复或协助执行的具体动作。",
    )


def _is_sensitive_entry(item: dict[str, Any]) -> bool:
    return bool(
        item.get("is_sensitive")
        or item.get("sensitive")
        or item.get("isSensitive")
        or item.get("ai_readable") is False
    )


def _format_inbox_notification_line(n: dict[str, Any]) -> str:
    status = "已读" if n.get("is_read") else "未读"
    star = "★" if n.get("is_important") else ""
    ntype = "公告" if n.get("kind") == "announcement" else "通知"
    title = str(n.get("title") or "").strip()
    if _is_sensitive_entry(n):
        return (
            f"- #{n.get('id')} {star}[{ntype}/{status}] [私密] **{title}（内容AI不可读）**"
            "（正文已隐藏，请前往个人中心「通知」亲自查收）"
        )
    snippet = redact_secrets(str(n.get("content") or ""), profile="strict")[:120]
    return f"- #{n.get('id')} {star}[{ntype}/{status}] **{title}**：{snippet}"


def _format_inbox_message_line(m: dict[str, Any]) -> str:
    status = "已读" if m.get("is_read") else "未读"
    star = "★" if m.get("is_important") else ""
    title = str(m.get("title") or "").strip()
    if _is_sensitive_entry(m):
        heading = f" **{title}（内容AI不可读）**" if title else " **（内容AI不可读）**"
        return (
            f"- #{m.get('id')} {star}[{status}] [私密] 来自用户 #{m.get('from_user_id')}{heading}"
            "（正文已隐藏，请前往个人中心「站内信箱」亲自查收）"
        )
    prefix = f"**{title}**：" if title else ""
    snippet = redact_secrets(str(m.get("content") or ""), profile="strict")[:120]
    return f"- #{m.get('id')} {star}[{status}] 来自用户 #{m.get('from_user_id')}：{prefix}{snippet}"


def _format_page_footer(
    label: str, *, shown: int, total: int | None, has_more: bool | None, page: int, limit: int
) -> str:
    if total is None:
        return ""
    pages = max(1, (total + max(1, limit) - 1) // max(1, limit))
    hint = f"；传 page={page + 1} 可翻下一页" if has_more else ""
    return (
        f"（{label}第 {page}/{pages} 页，本页 {shown} 条 / 共 {total} 条{hint}；"
        "传 detail_id=<编号> 可读全文）"
    )


def _format_activity(data: dict[str, Any]) -> str:
    parts: list[str] = []
    favorites = data.get("favorites")
    if isinstance(favorites, list):
        if not favorites:
            parts.append("### 我的收藏\n暂无收藏文章。")
        else:
            lines = [
                f"- [#{f.get('article_id')} {f.get('title')}]({f.get('url')})"
                for f in favorites
            ]
            parts.append("### 我的收藏\n" + "\n".join(lines))

    guestbook = data.get("guestbook")
    if isinstance(guestbook, list):
        if not guestbook:
            parts.append("### 我的河灯留言\n暂无留言记录。")
        else:
            status_map = {0: "待审核", 1: "已通过", 2: "已驳回"}
            lines = [
                f"- #{g.get('id')} [{status_map.get(g.get('approved', 0), '未知')}] "
                f"{str(g.get('content') or '')[:140]}"
                for g in guestbook
            ]
            parts.append("### 我的河灯留言\n" + "\n".join(lines))
    return "\n\n".join(parts) if parts else "暂无个人记录。"


def _format_inbox(
    data: dict[str, Any],
    *,
    kind: str = "overview",
    unread_only: bool = True,
) -> str:
    unread_n = data.get("unread_notifications", 0)
    unread_m = data.get("unread_messages", 0)
    page = int(data.get("page") or 1)
    limit = int(data.get("limit") or 15)
    filter_note = (
        "（当前仅看未读；若需查历史已读请传 unread_only=false；overview 已涵盖通知与站内信）"
        if unread_only
        else "（当前包含已读与未读；overview 已涵盖通知与站内信）"
    )
    parts = [f"未读统计：通知 **{unread_n}** 条，站内信 **{unread_m}** 条。{filter_note}"]

    notifications = data.get("notifications")
    if isinstance(notifications, list):
        if not notifications:
            parts.append("### 通知\n暂无符合条件的通知。")
        else:
            lines = [
                _format_inbox_notification_line(n) for n in notifications if isinstance(n, dict)
            ]
            footer = _format_page_footer(
                "通知",
                shown=len(lines),
                total=data.get("notifications_total"),
                has_more=data.get("notifications_has_more"),
                page=page,
                limit=limit,
            )
            block = "### 通知\n" + "\n".join(lines)
            if footer:
                block += "\n" + footer
            deletable_n = [
                int(n["id"])
                for n in notifications
                if isinstance(n, dict)
                and isinstance(n.get("id"), int)
                and not n.get("is_important")
            ]
            if deletable_n:
                block += (
                    f"\n本页可批量清理非重要通知ID（共 {len(deletable_n)} 条，"
                    f"删除请合并单次传入）：{deletable_n}"
                )
            parts.append(block)

    messages = data.get("messages")
    if isinstance(messages, list):
        if not messages:
            parts.append("### 站内信\n暂无符合条件的站内信。")
        else:
            lines = [_format_inbox_message_line(m) for m in messages if isinstance(m, dict)]
            footer = _format_page_footer(
                "站内信",
                shown=len(lines),
                total=data.get("messages_total"),
                has_more=data.get("messages_has_more"),
                page=page,
                limit=limit,
            )
            block = "### 站内信\n" + "\n".join(lines)
            if footer:
                block += "\n" + footer
            deletable_m = [
                int(m["id"])
                for m in messages
                if isinstance(m, dict)
                and isinstance(m.get("id"), int)
                and not m.get("is_important")
            ]
            if deletable_m:
                block += (
                    f"\n本页可批量清理非重要站内信ID（共 {len(deletable_m)} 条，"
                    f"删除请合并单次传入）：{deletable_m}"
                )
            parts.append(block)

    _ = kind
    return "\n\n".join(parts)


async def _run_my_inbox_detail(
    client: BlogV1Client,
    *,
    kind: Literal["overview", "notifications", "messages"],
    detail_id: int,
    config: RunnableConfig | None = None,
) -> str:
    if kind == "messages":
        res = await client.get(f"/api/v1/me/messages/{detail_id}", config=config)
        if not res.ok:
            return f"读取站内信 #{detail_id} 详情失败：{res.error_message}"
        m = res.data if isinstance(res.data, dict) else {}
        status = "已读" if m.get("is_read") else "未读"
        star = "★重要 " if m.get("is_important") else ""
        title = str(m.get("title") or "（无标题）").strip()
        if _is_sensitive_entry(m):
            return (
                f"### 站内信 #{m.get('id')}（{star}{status} / 私密）\n"
                f"- 发件人：用户 #{m.get('from_user_id')} | 时间：{m.get('created_at', '')}\n"
                f"- 标题：{title}（内容AI不可读）\n\n"
                "正文已隐藏，请前往个人中心「站内信箱」亲自查收。"
            )
        body = redact_secrets(str(m.get("content") or ""), profile="strict")[:4000]
        return (
            f"### 站内信 #{m.get('id')}（{star}{status}）\n"
            f"- 发件人：用户 #{m.get('from_user_id')} | 时间：{m.get('created_at', '')}\n"
            f"- 标题：{title}\n\n{body}"
        )

    res = await client.get(f"/api/v1/me/notifications/{detail_id}", config=config)
    if not res.ok:
        return f"读取通知 #{detail_id} 详情失败：{res.error_message}"
    n = res.data if isinstance(res.data, dict) else {}
    status = "已读" if n.get("is_read") else "未读"
    star = "★重要 " if n.get("is_important") else ""
    ntype = "公告" if n.get("kind") == "announcement" else "通知"
    title = str(n.get("title") or "（无标题）").strip()
    if _is_sensitive_entry(n):
        return (
            f"### {ntype} #{n.get('id')}（{star}{status} / 私密）\n"
            f"- 时间：{n.get('created_at', '')}\n"
            f"- 标题：{title}（内容AI不可读）\n\n正文已隐藏，请前往个人中心「通知」亲自查收。"
        )
    body = redact_secrets(str(n.get("content") or ""), profile="strict")[:4000]
    link = str(n.get("link") or "").strip()
    link_line = f"\n- 站内链接：{link}" if link else ""
    return (
        f"### {ntype} #{n.get('id')}（{star}{status}）\n"
        f"- 时间：{n.get('created_at', '')}{link_line}\n"
        f"- 标题：{title}\n\n{body}"
    )


async def _run_my_inbox(
    client: BlogV1Client,
    *,
    kind: Literal["overview", "notifications", "messages"] = "overview",
    unread_only: bool = True,
    important_only: bool = False,
    notice_type: Literal["", "announcement", "notice"] = "",
    query: str = "",
    page: int = 1,
    limit: int = 25,
    detail_id: int | None = None,
    config: RunnableConfig | None = None,
) -> str:
    if detail_id is not None:
        return await _run_my_inbox_detail(client, kind=kind, detail_id=detail_id, config=config)
    params: dict[str, Any] = {
        "kind": kind,
        "unread_only": str(unread_only).lower(),
        "limit": limit,
        "page": page,
    }
    if important_only:
        params["important_only"] = "true"
    if notice_type:
        params["notice_type"] = notice_type
    if query.strip():
        params["query"] = query.strip()[:120]
    res = await client.get("/api/v1/me/inbox", params=params, config=config)
    if not res.ok:
        return f"读取收件箱失败：{res.error_message}"
    return _format_inbox(
        res.data if isinstance(res.data, dict) else {},
        kind=kind,
        unread_only=unread_only,
    )


def _format_quota(data: dict[str, Any]) -> str:
    if data.get("unlimited"):
        return "### 我的对话额度\n当前账号不限额。"
    used = data.get("used", 0)
    limit = data.get("limit", 0)
    remaining = data.get("remaining", 0)
    lines = [
        f"### 我的对话额度\n- 已用 **{used}** / 上限 **{limit}** 轮，剩余 **{remaining}** 轮。"
    ]
    pending = data.get("pending_request")
    if isinstance(pending, dict):
        reason = str(pending.get("reason") or "未填理由")
        created = pending.get("created_at", "")
        lines.append(
            f"- 待处理重置申请：#{pending.get('id')}（提交于 {created}，理由：{reason}）"
        )
    else:
        lines.append("- 当前无待处理的额度重置申请。")
    return "\n".join(lines)


_SUPPORT_STATUS_LABELS: dict[str, str] = {
    "waiting_staff": "待客服处理",
    "waiting_user": "待用户确认",
    "resolved": "已解决",
}
_SUPPORT_KIND_LABELS: dict[str, str] = {"question": "咨询", "ticket": "工单"}


def _format_rating_suffix(case: dict[str, Any]) -> str:
    rating = case.get("rating")
    if not isinstance(rating, int) or rating < 1:
        return ""
    stars = "★" * rating + "☆" * (5 - rating)
    comment = str(case.get("ratingComment") or case.get("rating_comment") or "").strip()
    return f" | 评分: {stars} ({rating}/5" + (f"：{comment}" if comment else "") + ")"


def _format_support_case_line(case: dict[str, Any]) -> str:
    kind = _SUPPORT_KIND_LABELS.get(str(case.get("kind") or ""), str(case.get("kind") or ""))
    status = _SUPPORT_STATUS_LABELS.get(
        str(case.get("status") or ""), str(case.get("status") or "")
    )
    cat = str(case.get("category") or "").strip()
    meta = f"{kind} / {status} / category: {cat}" if cat else f"{kind} / {status}"
    suffix = _format_rating_suffix(case)
    return f"- #{case.get('id')} **{case.get('subject', '')}** [{meta}]{suffix}"


def _format_support_detail(data: dict[str, Any]) -> str:
    raw_case = data.get("case")
    case = raw_case if isinstance(raw_case, dict) else {}
    lines = [
        f"### 工单 #{case.get('id')}：{case.get('subject', '')}",
        _format_support_case_line(case),
    ]
    raw_events = data.get("events")
    items = raw_events.get("items") if isinstance(raw_events, dict) else []
    if isinstance(items, list) and items:
        lines.append("#### 沟通记录")
        sender_map = {"customer": "用户", "staff": "管理员", "assistant": "泠月喵"}
        for ev in items[-12:]:
            if not isinstance(ev, dict):
                continue
            who = sender_map.get(str(ev.get("sender") or ""), str(ev.get("sender") or ""))
            body = str(ev.get("body") or "").strip()[:800]
            action = str(ev.get("action") or "")
            lines.append(f"- **{who}**（{action}）：{body or '（无正文）'}")
    return "\n".join(lines)


async def _format_user_memories(
    memory_store: UserMemoryStore | None,
    config: RunnableConfig | None,
) -> str:
    uid = resolve_caller_uid(config)
    if memory_store is None or uid <= 0:
        return "当前未启用个人长期记忆功能。"
    rows = await memory_store.list_for_user(uid)
    if not rows:
        return "### 我的长期记忆\n暂无已保存的偏好或兴趣记忆。"
    lines = [f"### 我的长期记忆（共 {len(rows)} 条，跨会话有效）"]
    for item in rows:
        lines.append(f"- `{item.namespace}:{item.mem_key}`：{item.content}")
    return "\n".join(lines)


async def _handle_memory_action(
    memory_store: UserMemoryStore | None,
    *,
    action: Literal["save_memory", "forget_memory"],
    reason: str,
    config: RunnableConfig | None,
) -> tuple[str, dict[str, Any]]:
    uid = resolve_caller_uid(config)
    if memory_store is None or uid <= 0:
        return "当前未启用个人长期记忆存储，无法保存或清除。", {}
    if action == "save_memory":
        parsed = parse_memory_spec(reason)
        if parsed is None:
            return "请说明要记住的偏好或兴趣内容（例如 `preference:reply_style=回答简洁`）。", {}
        ns, key, content = parsed
        vec: list[float] | None = None
        if (
            settings.rag_hybrid_enabled
            and settings.embedding_base_url.strip()
            and settings.embedding_model.strip()
        ):
            with contextlib.suppress(Exception):
                from agent.v2.rag.worker import embed_texts_openai_compatible

                vecs = await asyncio.wait_for(
                    embed_texts_openai_compatible([f"{ns} {key} {content}"]),
                    timeout=1.5,
                )
                if vecs:
                    vec = vecs[0]
        saved = await memory_store.upsert(
            uid, namespace=ns, mem_key=key, content=content, embedding=vec
        )
        return f"已记住你的长期偏好 `{saved.namespace}:{saved.mem_key}`：{saved.content}", {}

    ns_opt, key_spec = parse_forget_spec(reason)
    if not key_spec:
        return "请提供要忘记的记忆键名（或填 `all` 清除全部长期记忆）。", {}
    if key_spec == "*":
        removed = await memory_store.clear_user(uid)
        return f"已清除你的全部 {removed} 条跨会话长期记忆。", {}
    removed = await memory_store.delete(uid, mem_key=key_spec, namespace=ns_opt)
    if removed <= 0:
        return (
            f"未找到名为 `{reason.strip()}` 的长期记忆，"
            "可先查 `my_activity(kind='memory')`。"
        ), {}
    return f"已忘记长期记忆 `{reason.strip()}`（共移除 {removed} 条）。", {}


async def _run_my_activity(
    client: BlogV1Client,
    *,
    kind: Literal["favorites", "guestbook", "quota", "fishing", "memory", "all"] = "favorites",
    limit: int = 20,
    memory_store: UserMemoryStore | None = None,
    config: RunnableConfig | None = None,
) -> str:
    parts: list[str] = []
    if kind in {"favorites", "guestbook", "all"}:
        res = await client.get(
            "/api/v1/me/activity",
            params={"kind": kind, "limit": limit},
            config=config,
        )
        if not res.ok:
            return f"读取个人记录失败：{res.error_message}"
        parts.append(_format_activity(res.data if isinstance(res.data, dict) else {}))
    if kind in {"quota", "all"}:
        qres = await client.get("/api/v1/me/quota", config=config)
        if not qres.ok:
            return f"读取对话额度失败：{qres.error_message}"
        parts.append(_format_quota(qres.data if isinstance(qres.data, dict) else {}))
    if kind == "fishing":
        parts.append(await _fetch_fishing_summary(client, config=config))
    if kind == "memory" or (kind == "all" and memory_store is not None):
        parts.append(await _format_user_memories(memory_store, config))
    return "\n\n".join(parts) if parts else "暂无个人记录。"


async def _mark_me_read(
    client: BlogV1Client,
    *,
    endpoint: str,
    label: str,
    ids: list[int],
    idem: str,
    config: RunnableConfig | None = None,
) -> str:
    res = await client.post(endpoint, json_body={"ids": ids}, config=config, idempotency_key=idem)
    if not res.ok:
        return f"标记{label}已读失败：{res.error_message}"
    affected = res.data.get("affected", 0) if isinstance(res.data, dict) else 0
    return f"已将 {affected} 条{label}标记为已读。"


async def _mark_me_state(
    client: BlogV1Client,
    *,
    endpoint: str,
    label: str,
    verb: str,
    ids: list[int],
    body: dict[str, Any],
    idem: str,
    config: RunnableConfig | None = None,
) -> str:
    if not ids:
        return f"批量{verb}{label}必须提供具体编号列表 ids。"
    res = await client.post(
        endpoint,
        json_body={"ids": ids, **body},
        config=config,
        idempotency_key=idem,
    )
    if not res.ok:
        return f"{verb}{label}失败：{res.error_message}"
    data = res.data if isinstance(res.data, dict) else {}
    affected = data.get("affected", 0)
    unread = data.get("unread_count")
    suffix = f"（当前剩余未读 {unread} 条）" if isinstance(unread, int) else ""
    return f"已将 {affected} 条{label}{verb}{suffix}。"


_STATE_ACTION_ROUTES: dict[str, tuple[str, str, str, dict[str, Any]]] = {
    "mark_notifications_unread": (
        "/api/v1/me/notifications/state",
        "通知",
        "标为未读",
        {"is_read": False},
    ),
    "mark_notifications_important": (
        "/api/v1/me/notifications/state",
        "通知",
        "标为重要",
        {"is_important": True},
    ),
    "unmark_notifications_important": (
        "/api/v1/me/notifications/state",
        "通知",
        "取消重要标记",
        {"is_important": False},
    ),
    "mark_messages_unread": (
        "/api/v1/me/messages/state",
        "站内信",
        "标为未读",
        {"is_read": False},
    ),
    "mark_messages_important": (
        "/api/v1/me/messages/state",
        "站内信",
        "标为重要",
        {"is_important": True},
    ),
    "unmark_messages_important": (
        "/api/v1/me/messages/state",
        "站内信",
        "取消重要标记",
        {"is_important": False},
    ),
}


async def _delete_me_inbox_items(
    client: BlogV1Client,
    *,
    is_message: bool,
    ids: list[int],
    folder: Literal["inbox", "outbox"],
    include_important: bool,
    idem: str,
    config: RunnableConfig | None,
) -> str:
    label = "站内信" if is_message else "通知"
    if not ids:
        return f"请提供要删除的{label}编号。"
    endpoint = "/api/v1/me/messages" if is_message else "/api/v1/me/notifications"
    body: dict[str, Any] = {"ids": ids, "skip_important": not include_important}
    if is_message:
        body["folder"] = folder
    res = await client.delete(endpoint, json_body=body, config=config, idempotency_key=idem)
    if not res.ok:
        return f"删除{label}失败：{res.error_message}"
    data = res.data if isinstance(res.data, dict) else {}
    affected = data.get("affected", 0)
    skipped = int(data.get("skipped_important") or 0)
    item_word = "信件" if is_message else "通知"
    skip_note = (
        f"（已自动跳过 {skipped} 条标为重要的{item_word}；"
        "若确需删除请明确确认 include_important=true）"
        if skipped > 0
        else ""
    )
    if is_message:
        box = "发件箱" if folder == "outbox" else "收件箱"
        return f"已从你的{box}删除 {affected} 条站内信副本{skip_note}。"
    return f"已删除 {affected} 条本人通知副本{skip_note}。"


async def _run_my_action(
    client: BlogV1Client,
    *,
    action: Literal[
        "favorite",
        "unfavorite",
        "mark_notifications_read",
        "mark_notifications_unread",
        "mark_notifications_important",
        "unmark_notifications_important",
        "mark_messages_read",
        "mark_messages_unread",
        "mark_messages_important",
        "unmark_messages_important",
        "delete_notification",
        "delete_message",
        "apply_quota",
        "grant_fishing_bait",
        "save_memory",
        "forget_memory",
    ],
    ids: list[int],
    amount: int = 5,
    folder: Literal["inbox", "outbox"] = "inbox",
    include_important: bool = False,
    reason: str = "",
    memory_store: UserMemoryStore | None = None,
    config: RunnableConfig | None = None,
) -> tuple[str, dict[str, Any]]:
    if action in {"save_memory", "forget_memory"}:
        return await _handle_memory_action(
            memory_store,
            action=action,
            reason=reason,
            config=config,
        )
    if action == "grant_fishing_bait":
        qty = ids[0] if ids and ids[0] > 0 else amount
        return await _grant_fishing_bait(amount=qty, reason=reason)
    idem = make_idempotency_key(
        config,
        action,
        payload={
            "ids": ids,
            "folder": folder,
            "include_important": include_important,
            "reason": reason,
        },
    )
    if action == "apply_quota":
        res = await client.post(
            "/api/v1/me/quota/apply",
            json_body={"reason": reason.strip() or None},
            config=config,
            idempotency_key=idem,
        )
        if not res.ok:
            return f"提交额度重置申请失败：{res.error_message}", {}
        rid = res.data.get("id") if isinstance(res.data, dict) else None
        return f"已提交对话额度重置申请（编号 #{rid}），管理员处理后会通过站内通知提醒你。", {}
    if action in {"favorite", "unfavorite"}:
        if not ids:
            return "请提供要收藏或取消收藏的文章编号。", {}
        aid = ids[0]
        res = (
            await client.post(f"/api/v1/me/favorites/{aid}", config=config, idempotency_key=idem)
            if action == "favorite"
            else await client.delete(
                f"/api/v1/me/favorites/{aid}", config=config, idempotency_key=idem
            )
        )
        if not res.ok:
            return f"操作失败：{res.error_message}", {}
        return f"已{'收藏' if action == 'favorite' else '取消收藏'}文章 #{aid}。", {}
    if action in {"mark_notifications_read", "mark_messages_read"}:
        is_msg = action == "mark_messages_read"
        msg = await _mark_me_read(
            client,
            endpoint="/api/v1/me/messages/read" if is_msg else "/api/v1/me/notifications/read",
            label="站内信" if is_msg else "通知",
            ids=ids,
            idem=idem,
            config=config,
        )
        return msg, {}
    if action in _STATE_ACTION_ROUTES:
        endpoint, label, verb, base_payload = _STATE_ACTION_ROUTES[action]
        payload = dict(base_payload)
        if action.startswith("mark_messages_") or action.startswith("unmark_messages_"):
            payload["folder"] = "inbox" if action == "mark_messages_unread" else folder
        msg = await _mark_me_state(
            client,
            endpoint=endpoint,
            label=label,
            verb=verb,
            ids=ids,
            body=payload,
            idem=idem,
            config=config,
        )
        return msg, {}
    msg = await _delete_me_inbox_items(
        client,
        is_message=action == "delete_message",
        ids=ids,
        folder=folder,
        include_important=include_important,
        idem=idem,
        config=config,
    )
    return msg, {}


async def _run_my_support_resolve(
    client: BlogV1Client,
    *,
    case_id: int | None,
    subject: str,
    body: str,
    rating: int | None,
    rating_comment: str,
    config: RunnableConfig | None,
) -> tuple[str, dict[str, Any]]:
    payload: dict[str, Any] = {
        "case_id": case_id,
        "subject": subject.strip(),
        "rating": rating,
        "rating_comment": rating_comment.strip(),
    }
    idem = make_idempotency_key(config, "support-resolve-rate", payload=payload)
    if case_id is None:
        res = await client.post(
            "/api/v1/me/support/cases",
            json_body={
                "kind": "question",
                "subject": subject.strip() or "在线答疑服务",
                "body": body.strip() or subject.strip() or "已在对话中完成答疑",
                "resolved": True,
                "rating": rating,
                "rating_comment": rating_comment.strip() or None,
            },
            config=config,
            idempotency_key=idem,
        )
    else:
        res = await client.post(
            f"/api/v1/me/support/cases/{case_id}/action",
            json_body={
                "action": "resolve",
                "rating": rating,
                "rating_comment": rating_comment.strip() or None,
            },
            config=config,
            idempotency_key=idem,
        )
        if not res.ok and res.status == 409 and rating is not None:
            res = await client.post(
                f"/api/v1/me/support/cases/{case_id}/action",
                json_body={
                    "action": "rate",
                    "rating": rating,
                    "rating_comment": rating_comment.strip() or None,
                },
                config=config,
                idempotency_key=make_idempotency_key(config, "support-rate", payload=payload),
            )
    if not res.ok:
        return f"确认解决或评分失败：{res.error_message}", {}
    data = res.data if isinstance(res.data, dict) else {}
    return f"已更新服务记录：{_format_support_case_line(data)}", {}


async def _run_my_support_read(
    client: BlogV1Client,
    *,
    action: Literal["list", "detail"],
    case_id: int | None,
    status: str,
    config: RunnableConfig | None,
) -> str:
    if action == "list":
        res = await client.get(
            "/api/v1/me/support/cases",
            params={"status": status.strip() or None},
            config=config,
        )
        if not res.ok:
            return f"查询我的工单失败：{res.error_message}"
        data = res.data if isinstance(res.data, dict) else {}
        raw_items = data.get("items")
        items = [r for r in raw_items if isinstance(r, dict)] if isinstance(raw_items, list) else []
        if not items:
            return "当前没有客服咨询或工单记录，也可以查看 [帮助与支持](/support)。"
        shown = items[:20]
        header = (
            f"### 我的咨询与工单（显示前 {len(shown)} / 共 {len(items)} 条）\n"
            if len(items) > len(shown)
            else "### 我的咨询与工单\n"
        )
        return header + "\n".join(_format_support_case_line(c) for c in shown)
    if not case_id:
        return "查看工单详情必须提供 case_id。"
    res = await client.get(f"/api/v1/me/support/cases/{case_id}", config=config)
    if not res.ok:
        return f"读取工单 #{case_id} 失败：{res.error_message}"
    return _format_support_detail(res.data if isinstance(res.data, dict) else {})


async def _run_my_support_open(
    client: BlogV1Client,
    *,
    kind: Literal["question", "ticket"],
    category: str = "",
    subject: str,
    body: str,
    config: RunnableConfig | None,
) -> str:
    clean_subject = subject.strip()
    clean_body = body.strip()
    clean_category = category.strip().lower()
    if not clean_subject or not clean_body:
        return "新建咨询或工单需要提供 subject 与 body。"
    payload: dict[str, Any] = {"kind": kind, "subject": clean_subject, "body": clean_body}
    if clean_category:
        payload["category"] = clean_category
    idem = make_idempotency_key(config, "support-open", payload=payload)
    res = await client.post(
        "/api/v1/me/support/cases",
        json_body=payload,
        config=config,
        idempotency_key=idem,
    )
    if not res.ok:
        return f"提交工单失败：{res.error_message}"
    data = res.data if isinstance(res.data, dict) else {}
    return f"已创建记录：{_format_support_case_line(data)}"


async def _run_my_support(
    client: BlogV1Client,
    *,
    action: Literal[
        "list",
        "detail",
        "open",
        "reply",
        "escalate",
        "resolve_and_rate",
        "prompt_feedback",
    ],
    case_id: int | None = None,
    kind: Literal["question", "ticket"] = "question",
    category: str = "",
    subject: str = "",
    body: str = "",
    status: str = "",
    rating: int | None = None,
    rating_comment: str = "",
    config: RunnableConfig | None = None,
) -> tuple[str, dict[str, Any]]:
    if action == "prompt_feedback":
        clean_subject = subject.strip()[:120] or "本次在线服务"
        return (
            "已在对话框下方展示「确认已解决 + 五星评分」反馈卡片，请邀请用户确认并打分。",
            {
                "client_action": {
                    "action": "support_feedback",
                    "case_id": case_id,
                    "subject": clean_subject,
                    "summary": body.strip()[:300],
                }
            },
        )
    if action in {"list", "detail"}:
        read_text = await _run_my_support_read(
            client, action=action, case_id=case_id, status=status, config=config
        )
        return read_text, {}
    if action == "open":
        open_text = await _run_my_support_open(
            client,
            kind=kind,
            category=category,
            subject=subject,
            body=body,
            config=config,
        )
        return open_text, {}
    if action == "resolve_and_rate":
        return await _run_my_support_resolve(
            client,
            case_id=case_id,
            subject=subject,
            body=body,
            rating=rating,
            rating_comment=rating_comment,
            config=config,
        )
    if not case_id:
        return f"执行 `{action}` 必须提供 case_id。", {}
    idem = make_idempotency_key(
        config, f"support-{action}", payload={"case_id": case_id, "body": body.strip()}
    )
    res = await client.post(
        f"/api/v1/me/support/cases/{case_id}/action",
        json_body={"action": action, "body": body.strip() or None},
        config=config,
        idempotency_key=idem,
    )
    if not res.ok:
        return f"工单操作失败：{res.error_message}", {}
    data = res.data if isinstance(res.data, dict) else {}
    return f"已更新工单：{_format_support_case_line(data)}", {}


async def _run_request_operator_decision(
    client: BlogV1Client,
    *,
    category: str,
    summary: str,
    requested_action: str,
    config: RunnableConfig | None = None,
) -> tuple[str, dict[str, Any]]:
    ctx = current_run_context()
    configurable = (config or {}).get("configurable") or {}
    raw_conv = ctx.conversation_id if ctx is not None else configurable.get("conversation_id", 0)
    conversation_id = int(raw_conv) if isinstance(raw_conv, int) and raw_conv > 0 else 0
    if conversation_id <= 0:
        return "当前不在有效会话上下文中，无法发起异步运营协作，请改用常规工单。", {}

    clean_cat = category.strip().lower()[:48]
    safe_summary = redact_secrets(" ".join(summary.split()), profile="strict")[:400]
    safe_action = redact_secrets(" ".join(requested_action.split()), profile="strict")[:120]
    if not clean_cat or not safe_summary or not safe_action:
        return "发起运营协作申请需要填写有效的 category、summary 与 requested_action。", {}

    trace_id = (ctx.trace_id if ctx is not None else "").strip()[:64]
    payload: dict[str, Any] = {
        "conversation_id": conversation_id,
        "category": clean_cat,
        "summary": safe_summary,
        "requested_action": safe_action,
    }
    if trace_id:
        payload["source_trace_id"] = trace_id
    idem = make_idempotency_key(config, "operator-escalation", payload=payload)
    res = await client.post(
        "/api/v1/me/support/escalations",
        json_body=payload,
        config=config,
        idempotency_key=idem,
    )
    if not res.ok:
        return f"未能提交实时运营协作申请：{res.error_message}", {}
    data = res.data if isinstance(res.data, dict) else {}
    case_id = data.get("case_id")
    degraded = bool(data.get("degraded_to_manual"))
    expires_at = str(data.get("expires_at") or "")
    note = (
        f"已为你提交运营协作工单 #{case_id}（当前请求较多，已自动转为常规工单跟进）；"
        "你可以继续与我正常对话，运营处理完成后会通过站内通知提醒你。"
        if degraded
        else f"已向站长/运营官异步提交协作申请（单号 #{case_id}），当前对话不会被阻塞，"
        "我们可以继续聊别的话题；运营批复后状态卡会自动更新并在后续对话中同步给你。"
    )
    return (
        note,
        {
            "client_action": {
                "action": "operator_escalation",
                "case_id": case_id,
                "category": clean_cat,
                "requested_action": safe_action,
                "status": "pending",
                "degraded_to_manual": degraded,
                "expires_at": expires_at,
            }
        },
    )


def build_me_tools(
    client: BlogV1Client,
    *,
    extension_catalog: str = "",
    user_memory_store: UserMemoryStore | None = None,
) -> list[BaseTool]:
    """Build the personal tools for authenticated users."""

    async def my_inbox(
        config: RunnableConfig,
        kind: Literal["overview", "notifications", "messages"] = "overview",
        unread_only: bool = True,
        important_only: bool = False,
        notice_type: Literal["", "announcement", "notice"] = "",
        query: str = "",
        page: int = 1,
        limit: int = 25,
        detail_id: int | None = None,
    ) -> str:
        return await _run_my_inbox(
            client,
            kind=kind,
            unread_only=unread_only,
            important_only=important_only,
            notice_type=notice_type,
            query=query,
            page=page,
            limit=limit,
            detail_id=detail_id,
            config=config,
        )

    async def my_activity(
        config: RunnableConfig,
        kind: Literal["favorites", "guestbook", "quota", "fishing", "memory", "all"] = "favorites",
        limit: int = 20,
    ) -> str:
        return await _run_my_activity(
            client, kind=kind, limit=limit, memory_store=user_memory_store, config=config
        )

    async def my_action(
        action: Literal[
            "favorite",
            "unfavorite",
            "mark_notifications_read",
            "mark_notifications_unread",
            "mark_notifications_important",
            "unmark_notifications_important",
            "mark_messages_read",
            "mark_messages_unread",
            "mark_messages_important",
            "unmark_messages_important",
            "apply_quota",
            "grant_fishing_bait",
            "save_memory",
            "forget_memory",
        ],
        config: RunnableConfig,
        ids: list[int] | None = None,
        folder: Literal["inbox", "outbox"] = "inbox",
        reason: str = "",
    ) -> tuple[str, dict[str, Any]]:
        return await _run_my_action(
            client,
            action=action,
            ids=ids or [],
            folder=folder,
            reason=reason,
            memory_store=user_memory_store,
            config=config,
        )

    async def my_delete_notifications(
        ids: list[int],
        config: RunnableConfig,
        include_important: bool = False,
    ) -> str:
        text, _ = await _run_my_action(
            client,
            action="delete_notification",
            ids=ids,
            include_important=include_important,
            reason="",
            config=config,
        )
        return text

    async def my_delete_messages(
        ids: list[int],
        config: RunnableConfig,
        folder: Literal["inbox", "outbox"] = "inbox",
        include_important: bool = False,
    ) -> str:
        text, _ = await _run_my_action(
            client,
            action="delete_message",
            ids=ids,
            folder=folder,
            include_important=include_important,
            reason="",
            config=config,
        )
        return text

    async def my_support(
        action: Literal[
            "list",
            "detail",
            "open",
            "reply",
            "escalate",
            "resolve_and_rate",
            "prompt_feedback",
        ],
        config: RunnableConfig,
        case_id: int | None = None,
        kind: Literal["question", "ticket"] = "question",
        category: str = "",
        subject: str = "",
        body: str = "",
        status: str = "",
        rating: int | None = None,
        rating_comment: str = "",
    ) -> tuple[str, dict[str, Any]]:
        return await _run_my_support(
            client,
            action=action,
            case_id=case_id,
            kind=kind,
            category=category,
            subject=subject,
            body=body,
            status=status,
            rating=rating,
            rating_comment=rating_comment,
            config=config,
        )

    async def request_operator_decision(
        category: str,
        summary: str,
        requested_action: str,
        config: RunnableConfig,
    ) -> tuple[str, dict[str, Any]]:
        return await _run_request_operator_decision(
            client,
            category=category,
            summary=summary,
            requested_action=requested_action,
            config=config,
        )

    support_desc = "处理个人客服工单与评分（查/建/回/转人工/完结打分/弹评分卡）。"
    if extension_catalog.strip():
        support_desc += f"扩展分类：{extension_catalog.strip()}（先查 FAQ 再 open）。"

    return [
        StructuredTool.from_function(
            coroutine=my_inbox,
            name="my_inbox",
            description="查未读统计、筛选/翻页看通知和站内信，或传 detail_id 读全文。",
            args_schema=MyInboxArgs,
        ),
        StructuredTool.from_function(
            coroutine=my_activity,
            name="my_activity",
            description="查收藏、留言、额度、钓鱼或长期记忆。",
            args_schema=MyActivityArgs,
        ),
        StructuredTool.from_function(
            coroutine=my_action,
            name="my_action",
            description="个人操作：收藏、标已读/未读/重要、申额度、赏鱼饵、记忘长期偏好。",
            args_schema=MyActionArgs,
            response_format="content_and_artifact",
        ),
        StructuredTool.from_function(
            coroutine=my_delete_notifications,
            name="my_delete_notifications",
            description="批量删本人通知（弹确认卡，≤50，默认跳过重要）。",
            args_schema=MyDeleteNotificationsArgs,
        ),
        StructuredTool.from_function(
            coroutine=my_delete_messages,
            name="my_delete_messages",
            description="批量删本人站内信（弹确认卡，≤50，默认跳过重要）。",
            args_schema=MyDeleteMessagesArgs,
        ),
        StructuredTool.from_function(
            coroutine=my_support,
            name="my_support",
            description=support_desc,
            args_schema=MySupportArgs,
            response_format="content_and_artifact",
        ),
        StructuredTool.from_function(
            coroutine=request_operator_decision,
            name="request_operator_decision",
            description="异步向站长/运营官提交审批或协作申请（非阻塞，带进度卡）。",
            args_schema=RequestOperatorDecisionArgs,
            response_format="content_and_artifact",
        ),
    ]
