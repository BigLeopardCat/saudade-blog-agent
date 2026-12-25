"""Personal authenticated user tools (`/api/v1/me/*`): Tier 0 reads + Tier 1/2 actions."""

from __future__ import annotations

import hashlib
import json
import uuid
from typing import Any, Literal

from langchain_core.runnables import RunnableConfig
from langchain_core.tools import BaseTool, StructuredTool
from pydantic import BaseModel, Field

from agent.v2.client import BlogV1Client
from agent.v2.middleware import current_tool_call_id
from agent.v2.redaction import redact_secrets
from agent.v2.state import current_run_context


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
        default="overview",
        description="查看类型：overview（未读概览+列表）、notifications（通知）、messages（站内信）。",
    )
    unread_only: bool = Field(default=True, description="是否仅看未读，默认 true。")
    limit: int = Field(default=15, ge=1, le=50, description="返回条数。")


class MyActivityArgs(BaseModel):
    kind: Literal["favorites", "guestbook", "quota", "all"] = Field(
        default="favorites",
        description="查看个人记录：favorites（我的收藏）、guestbook（我的河灯留言）、quota（对话额度与申请状态）、all。",
    )
    limit: int = Field(default=20, ge=1, le=50, description="返回条数。")


class MyActionArgs(BaseModel):
    action: Literal[
        "favorite",
        "unfavorite",
        "mark_notifications_read",
        "mark_messages_read",
        "apply_quota",
    ] = Field(
        ...,
        description=(
            "个人低风险操作：favorite/unfavorite（收藏文章）、"
            "mark_notifications_read/mark_messages_read（标已读，ids 留空为全读）、"
            "apply_quota（申请重置对话额度，可选填 reason）。"
        ),
    )
    ids: list[int] = Field(default_factory=list, description="目标编号列表（文章或消息 ID）。")
    reason: str = Field(default="", description="apply_quota 时的申请理由（可选）。")


class MyDeleteNotificationsArgs(BaseModel):
    ids: list[int] = Field(..., min_length=1, description="要永久删除的本人通知编号列表。")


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
        description=(
            "对话内客服与工单操作：list（查看我的工单）、detail（查看单条详情）、"
            "open（新建咨询或人工工单）、reply（补充回复）、escalate（转为人工工单）、"
            "resolve_and_rate（标记已解决并提交 1-5 星评分与评语）、"
            "prompt_feedback（仅在答疑或工单确实处理完结后展示「确认已解决 + 五星评分」交互卡；"
            "仍在追问申请参数时勿提前调用）。"
        ),
    )
    case_id: int | None = Field(
        default=None,
        gt=0,
        description=(
            "工单编号（detail/reply/escalate 必填，resolve_and_rate/prompt_feedback 可选）。"
        ),
    )
    kind: Literal["question", "ticket"] = Field(
        default="question",
        description="open 时的类型：question（咨询）或 ticket（需管理员人工跟进的工单）。",
    )
    category: str = Field(
        default="",
        description="open 时可选扩展工单分类标识（如 FAQ 条目中标注的 category）。",
    )
    subject: str = Field(
        default="",
        description="工单主题（open 必填；prompt_feedback/无工单快速评分时简写问题主题）。",
    )
    body: str = Field(default="", description="问题描述或回复内容。")
    status: str = Field(
        default="",
        description="list 时可选状态筛选：waiting_staff、waiting_user、resolved。",
    )
    rating: int | None = Field(default=None, ge=1, le=5, description="1 至 5 星服务评分。")
    rating_comment: str = Field(default="", description="可选服务评价文字（最多 500 字）。")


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


def _format_inbox_notification_line(n: dict[str, Any]) -> str:
    status = "已读" if n.get("is_read") else "未读"
    title = str(n.get("title") or "").strip()
    if n.get("is_sensitive"):
        return (
            f"- #{n.get('id')} [{status}] [私密] **{title}（内容AI不可读）**"
            "（正文已隐藏，请前往个人中心「通知」亲自查收）"
        )
    snippet = redact_secrets(str(n.get("content") or ""), profile="strict")[:120]
    return f"- #{n.get('id')} [{status}] **{title}**：{snippet}"


def _format_inbox_message_line(m: dict[str, Any]) -> str:
    status = "已读" if m.get("is_read") else "未读"
    title = str(m.get("title") or "").strip()
    if m.get("is_sensitive"):
        heading = f" **{title}（内容AI不可读）**" if title else " **（内容AI不可读）**"
        return (
            f"- #{m.get('id')} [{status}] [私密] 来自用户 #{m.get('from_user_id')}{heading}"
            "（正文已隐藏，请前往个人中心「站内信箱」亲自查收）"
        )
    prefix = f"**{title}**：" if title else ""
    snippet = redact_secrets(str(m.get("content") or ""), profile="strict")[:120]
    return f"- #{m.get('id')} [{status}] 来自用户 #{m.get('from_user_id')}：{prefix}{snippet}"


def _format_inbox(
    data: dict[str, Any],
    *,
    kind: str = "overview",
    unread_only: bool = True,
) -> str:
    unread_n = data.get("unread_notifications", 0)
    unread_m = data.get("unread_messages", 0)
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
            parts.append("### 通知\n" + "\n".join(lines))

    messages = data.get("messages")
    if isinstance(messages, list):
        if not messages:
            parts.append("### 站内信\n暂无符合条件的站内信。")
        else:
            lines = [_format_inbox_message_line(m) for m in messages if isinstance(m, dict)]
            parts.append("### 站内信\n" + "\n".join(lines))

    _ = kind
    return "\n\n".join(parts)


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


async def _run_my_inbox(
    client: BlogV1Client,
    *,
    kind: Literal["overview", "notifications", "messages"] = "overview",
    unread_only: bool = True,
    limit: int = 15,
    config: RunnableConfig | None = None,
) -> str:
    res = await client.get(
        "/api/v1/me/inbox",
        params={"kind": kind, "unread_only": str(unread_only).lower(), "limit": limit},
        config=config,
    )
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


async def _run_my_activity(
    client: BlogV1Client,
    *,
    kind: Literal["favorites", "guestbook", "quota", "all"] = "favorites",
    limit: int = 20,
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
    return "\n\n".join(parts) if parts else "暂无个人记录。"


async def _run_my_action(
    client: BlogV1Client,
    *,
    action: Literal[
        "favorite",
        "unfavorite",
        "mark_notifications_read",
        "mark_messages_read",
        "delete_notification",
        "apply_quota",
    ],
    ids: list[int],
    reason: str = "",
    config: RunnableConfig | None = None,
) -> str:
    idem = make_idempotency_key(config, action, payload={"ids": ids, "reason": reason})
    if action == "apply_quota":
        res = await client.post(
            "/api/v1/me/quota/apply",
            json_body={"reason": reason.strip() or None},
            config=config,
            idempotency_key=idem,
        )
        if not res.ok:
            return f"提交额度重置申请失败：{res.error_message}"
        rid = res.data.get("id") if isinstance(res.data, dict) else None
        return f"已提交对话额度重置申请（编号 #{rid}），管理员处理后会通过站内通知提醒你。"
    if action in {"favorite", "unfavorite"}:
        if not ids:
            return "请提供要收藏或取消收藏的文章编号。"
        aid = ids[0]
        res = (
            await client.post(f"/api/v1/me/favorites/{aid}", config=config, idempotency_key=idem)
            if action == "favorite"
            else await client.delete(
                f"/api/v1/me/favorites/{aid}", config=config, idempotency_key=idem
            )
        )
        if not res.ok:
            return f"操作失败：{res.error_message}"
        return f"已{'收藏' if action == 'favorite' else '取消收藏'}文章 #{aid}。"

    if action == "mark_notifications_read":
        res = await client.post(
            "/api/v1/me/notifications/read",
            json_body={"ids": ids},
            config=config,
            idempotency_key=idem,
        )
        if not res.ok:
            return f"标记通知已读失败：{res.error_message}"
        affected = res.data.get("affected", 0) if isinstance(res.data, dict) else 0
        return f"已将 {affected} 条通知标记为已读。"

    if action == "mark_messages_read":
        res = await client.post(
            "/api/v1/me/messages/read",
            json_body={"ids": ids},
            config=config,
            idempotency_key=idem,
        )
        if not res.ok:
            return f"标记站内信已读失败：{res.error_message}"
        affected = res.data.get("affected", 0) if isinstance(res.data, dict) else 0
        return f"已将 {affected} 条站内信标记为已读。"

    if not ids:
        return "请提供要删除的通知编号。"
    res = await client.delete(
        "/api/v1/me/notifications",
        json_body={"ids": ids},
        config=config,
        idempotency_key=idem,
    )
    if not res.ok:
        return f"删除通知失败：{res.error_message}"
    affected = res.data.get("affected", 0) if isinstance(res.data, dict) else 0
    return f"已删除 {affected} 条本人通知副本。"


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
) -> list[BaseTool]:
    """Build the 5 personal tools for authenticated users."""

    async def my_inbox(
        config: RunnableConfig,
        kind: Literal["overview", "notifications", "messages"] = "overview",
        unread_only: bool = True,
        limit: int = 15,
    ) -> str:
        return await _run_my_inbox(
            client, kind=kind, unread_only=unread_only, limit=limit, config=config
        )

    async def my_activity(
        config: RunnableConfig,
        kind: Literal["favorites", "guestbook", "quota", "all"] = "favorites",
        limit: int = 20,
    ) -> str:
        return await _run_my_activity(client, kind=kind, limit=limit, config=config)

    async def my_action(
        action: Literal[
            "favorite",
            "unfavorite",
            "mark_notifications_read",
            "mark_messages_read",
            "apply_quota",
        ],
        config: RunnableConfig,
        ids: list[int] | None = None,
        reason: str = "",
    ) -> str:
        return await _run_my_action(
            client, action=action, ids=ids or [], reason=reason, config=config
        )

    async def my_delete_notifications(
        ids: list[int],
        config: RunnableConfig,
    ) -> str:
        return await _run_my_action(
            client, action="delete_notification", ids=ids, reason="", config=config
        )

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

    support_desc = (
        "在对话框内直接处理客服工单与满意度评分：查询/提交/补充/转人工工单，"
        "确认已解决并打 1-5 星评分，或在答疑完成后弹出「确认已解决 + 五星评分」卡片。"
    )
    if extension_catalog.strip():
        support_desc += (
            f"当前支持扩展工单分类：{extension_catalog.strip()}"
            "（申请前建议先查 FAQ 了解要求，open 时传入对应 category）。"
        )

    return [
        StructuredTool.from_function(
            coroutine=my_inbox,
            name="my_inbox",
            description="查看当前用户的未读统计、站内通知或私信列表。",
            args_schema=MyInboxArgs,
        ),
        StructuredTool.from_function(
            coroutine=my_activity,
            name="my_activity",
            description="查看当前用户的文章收藏、河灯留言记录或对话额度与重置申请状态。",
            args_schema=MyActivityArgs,
        ),
        StructuredTool.from_function(
            coroutine=my_action,
            name="my_action",
            description="执行个人常规操作：收藏/取消收藏文章、标通知/私信已读、申请重置对话额度。",
            args_schema=MyActionArgs,
        ),
        StructuredTool.from_function(
            coroutine=my_delete_notifications,
            name="my_delete_notifications",
            description="永久删除本人的站内通知副本（高危操作，自动弹确认卡）。",
            args_schema=MyDeleteNotificationsArgs,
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
            description=(
                "遇到需要站长/运营官审批或越权决策的请求时，异步向运营侧发起协作申请（非阻塞，"
                "不打断后续对话，并展示实时进度卡；仅已登录常规账号可用，受频次限制）。"
            ),
            args_schema=RequestOperatorDecisionArgs,
            response_format="content_and_artifact",
        ),
    ]
