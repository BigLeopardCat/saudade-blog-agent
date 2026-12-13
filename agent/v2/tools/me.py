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


def make_idempotency_key(
    config: RunnableConfig | None,
    action: str,
    *,
    payload: Any = None,
) -> str:
    """Create a deterministic ASCII Idempotency-Key (8..128 chars) per LangGraph step."""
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
    kind: Literal["favorites", "guestbook", "all"] = Field(
        default="favorites",
        description="查看个人记录：favorites（我的收藏）、guestbook（我的河灯留言）、all。",
    )
    limit: int = Field(default=20, ge=1, le=50, description="返回条数。")


class MyActionArgs(BaseModel):
    action: Literal[
        "favorite",
        "unfavorite",
        "mark_notifications_read",
        "mark_messages_read",
        "delete_notification",
    ] = Field(
        ...,
        description=(
            "个人操作：favorite/unfavorite（收藏/取消收藏文章，ids 传文章编号）、"
            "mark_notifications_read/mark_messages_read（标记已读，ids 留空表示全部已读）、"
            "delete_notification（永久删除本人通知副本，高危操作将自动弹出确认卡）。"
        ),
    )
    ids: list[int] = Field(
        default_factory=list,
        description="目标编号列表（收藏填文章 ID，通知/私信填消息 ID）。",
    )


def _format_inbox(data: dict[str, Any]) -> str:
    unread_n = data.get("unread_notifications", 0)
    unread_m = data.get("unread_messages", 0)
    parts = [f"未读统计：通知 **{unread_n}** 条，站内信 **{unread_m}** 条。"]

    notifications = data.get("notifications")
    if isinstance(notifications, list):
        if not notifications:
            parts.append("### 通知\n暂无符合条件的通知。")
        else:
            lines = [
                f"- #{n.get('id')} [{'已读' if n.get('is_read') else '未读'}] "
                f"**{n.get('title', '')}**：{str(n.get('content') or '')[:120]}"
                for n in notifications
            ]
            parts.append("### 通知\n" + "\n".join(lines))

    messages = data.get("messages")
    if isinstance(messages, list):
        if not messages:
            parts.append("### 站内信\n暂无符合条件的站内信。")
        else:
            lines = [
                f"- #{m.get('id')} [{'已读' if m.get('is_read') else '未读'}] "
                f"来自用户 #{m.get('from_user_id')}：{str(m.get('content') or '')[:120]}"
                for m in messages
            ]
            parts.append("### 站内信\n" + "\n".join(lines))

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
    return _format_inbox(res.data if isinstance(res.data, dict) else {})


async def _run_my_activity(
    client: BlogV1Client,
    *,
    kind: Literal["favorites", "guestbook", "all"] = "favorites",
    limit: int = 20,
    config: RunnableConfig | None = None,
) -> str:
    res = await client.get(
        "/api/v1/me/activity",
        params={"kind": kind, "limit": limit},
        config=config,
    )
    if not res.ok:
        return f"读取个人记录失败：{res.error_message}"
    return _format_activity(res.data if isinstance(res.data, dict) else {})


async def _run_my_action(
    client: BlogV1Client,
    *,
    action: Literal[
        "favorite",
        "unfavorite",
        "mark_notifications_read",
        "mark_messages_read",
        "delete_notification",
    ],
    ids: list[int],
    config: RunnableConfig | None = None,
) -> str:
    idem = make_idempotency_key(config, action, payload={"ids": ids})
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


def build_me_tools(client: BlogV1Client) -> list[BaseTool]:
    """Build the 3 personal tools for authenticated users."""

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
        kind: Literal["favorites", "guestbook", "all"] = "favorites",
        limit: int = 20,
    ) -> str:
        return await _run_my_activity(client, kind=kind, limit=limit, config=config)

    async def my_action(
        action: Literal[
            "favorite",
            "unfavorite",
            "mark_notifications_read",
            "mark_messages_read",
            "delete_notification",
        ],
        config: RunnableConfig,
        ids: list[int] | None = None,
    ) -> str:
        return await _run_my_action(client, action=action, ids=ids or [], config=config)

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
            description="查看当前用户的文章收藏列表或自己发过的河灯留言及审核状态。",
            args_schema=MyActivityArgs,
        ),
        StructuredTool.from_function(
            coroutine=my_action,
            name="my_action",
            description="执行个人轻操作：收藏/取消收藏文章、标通知/私信已读，或删除本人通知。",
            args_schema=MyActionArgs,
        ),
    ]
