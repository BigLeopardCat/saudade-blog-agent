"""Tier 2 high-impact admin tools split cleanly by risk boundary (ADR-0041)."""

from __future__ import annotations

from typing import Literal

from langchain_core.runnables import RunnableConfig
from langchain_core.tools import BaseTool, StructuredTool
from pydantic import BaseModel, Field

from agent.v2.client import BlogV1Client
from agent.v2.tools.admin_gallery import _run_admin_manage_gallery
from agent.v2.tools.me import make_idempotency_key

DeleteResource = Literal[
    "article",
    "talk",
    "comment",
    "guestbook",
    "category",
    "tag",
    "todo",
    "announcement",
    "gallery_folder",
    "gallery_image",
]


_HIGH_BLAST_DELETE_CAP = 20
_QUEUE_DELETE_CAP = 50
_HIGH_BLAST_RESOURCES = frozenset({"article", "category", "gallery_folder"})


class AdminDeleteRecordsArgs(BaseModel):
    resource: DeleteResource = Field(..., description="资源类型。")
    ids: list[int] = Field(
        ...,
        min_length=1,
        max_length=_QUEUE_DELETE_CAP,
        description="ID列表。",
    )
    tag_level: Literal["one", "two"] | None = Field(default=None, description="删tag必填:one/two。")


class AdminSanctionAccountArgs(BaseModel):
    user_id: int = Field(..., gt=0, description="用户编号。")
    action: Literal["freeze", "mute", "set_role"] = Field(..., description="freeze/mute/set_role。")
    role: str = Field(default="", description="目标角色（user/zako/admin）。")
    duration_hours: int | None = Field(default=None, ge=1, description="禁言小时数。")


class AdminPublishAnnouncementArgs(BaseModel):
    title: str = Field(default="", description="标题（新建必填）。")
    content: str = Field(default="", description="正文（新建必填）。")
    announcement_id: int | None = Field(
        default=None, gt=0, description="已有公告编号（传则更新）。"
    )
    pinned: bool | None = Field(default=None, description="是否置顶。")


class AdminReplyCommentArgs(BaseModel):
    comment_id: int = Field(..., gt=0, description="评论编号。")
    content: str = Field(..., min_length=1, max_length=300, description="回复正文（≤300字）。")


def _affected_zero(data: object) -> bool:
    return isinstance(data, dict) and "affected" in data and int(data["affected"] or 0) == 0


async def _delete_taxonomy_or_folder(
    client: BlogV1Client,
    *,
    resource: Literal["category", "tag", "gallery_folder"],
    ids: list[int],
    tag_level: Literal["one", "two"] | None,
    config: RunnableConfig | None,
) -> str:
    if resource == "gallery_folder":
        results = [
            await _run_admin_manage_gallery(
                client, action="delete_folder", folder_id=target_id, config=config
            )
            for target_id in ids
        ]
        return "\n".join(results)

    if resource == "tag":
        if tag_level not in {"one", "two"}:
            return (
                "删除标签必须指定 tag_level='one'（一级标签）或 'two'（二级标签），"
                "避免跨层级误删。"
            )
        body: dict[str, object] = {"ids": ids, "level": tag_level}
        res = await client.delete(
            "/api/v1/admin/taxonomy/tag",
            json_body=body,
            config=config,
            idempotency_key=make_idempotency_key(
                config, f"taxonomy-delete-tag-{tag_level}", payload=body
            ),
        )
        if not res.ok:
            return f"删除标签失败：{res.error_message}"
        if _affected_zero(res.data):
            return f"未删除任何标签（目标编号不存在或与层级 {tag_level} 不匹配）：{ids}。"
        return f"已删除 {tag_level} 级标签：{ids}。"

    cat_body: dict[str, object] = {"ids": ids}
    res = await client.delete(
        "/api/v1/admin/taxonomy/category",
        json_body=cat_body,
        config=config,
        idempotency_key=make_idempotency_key(config, "taxonomy-delete-category", payload=cat_body),
    )
    if not res.ok:
        return f"删除分类失败：{res.error_message}"
    if _affected_zero(res.data):
        return f"未删除任何分类（目标编号不存在）：{ids}。"
    return f"已删除分类：{ids}。"


async def _run_admin_delete_records(
    client: BlogV1Client,
    *,
    resource: DeleteResource,
    ids: list[int],
    tag_level: Literal["one", "two"] | None = None,
    config: RunnableConfig | None = None,
) -> str:
    if resource in _HIGH_BLAST_RESOURCES and len(ids) > _HIGH_BLAST_DELETE_CAP:
        return (
            f"永久删除 {resource} 属于高影响操作，单次最多支持 {_HIGH_BLAST_DELETE_CAP} 条，"
            f"当前传入 {len(ids)} 条，请分批确认。"
        )
    if resource == "article":
        body = {"action": "delete", "article_ids": ids}
        res = await client.post(
            "/api/v1/admin/articles/actions",
            json_body=body,
            config=config,
            idempotency_key=make_idempotency_key(config, "article-delete", payload=body),
        )
        return f"删除文章失败：{res.error_message}" if not res.ok else f"已永久删除文章：{ids}。"

    if resource in {"comment", "guestbook"}:
        body = {"resource": resource, "action": "delete", "ids": ids}
        res = await client.post(
            "/api/v1/admin/moderation/actions",
            json_body=body,
            config=config,
            idempotency_key=make_idempotency_key(config, f"mod-{resource}-delete", payload=body),
        )
        return (
            f"删除 {resource} 失败：{res.error_message}"
            if not res.ok
            else f"已删除 {resource}：{ids}。"
        )

    if resource in {"category", "tag", "gallery_folder"}:
        return await _delete_taxonomy_or_folder(
            client, resource=resource, ids=ids, tag_level=tag_level, config=config
        )

    if resource == "gallery_image":
        return await _run_admin_manage_gallery(
            client, action="delete_images", image_ids=ids, config=config
        )

    endpoint_labels: dict[str, tuple[str, str]] = {
        "talk": ("/api/v1/admin/talks", "说说"),
        "todo": ("/api/v1/admin/todos", "待办"),
        "announcement": ("/api/v1/admin/announcements", "公告"),
    }
    endpoint, label = endpoint_labels[resource]
    res = await client.delete(
        endpoint,
        json_body={"ids": ids},
        config=config,
        idempotency_key=make_idempotency_key(config, f"{resource}-delete", payload={"ids": ids}),
    )
    if not res.ok:
        return f"删除{label}失败：{res.error_message}"
    if _affected_zero(res.data):
        return f"未删除任何{label}（目标编号不存在）：{ids}。"
    return f"已删除{label}：{ids}。"


async def _run_admin_sanction_account(
    client: BlogV1Client,
    *,
    user_id: int,
    action: Literal["freeze", "mute", "set_role"],
    role: str = "",
    duration_hours: int | None = None,
    config: RunnableConfig | None = None,
) -> str:
    body: dict[str, object] = {"action": action}
    if role.strip():
        body["role"] = role.strip()
    if duration_hours is not None:
        body["duration_hours"] = duration_hours
    res = await client.post(
        f"/api/v1/admin/accounts/{user_id}/action",
        json_body=body,
        config=config,
        idempotency_key=make_idempotency_key(config, f"account-{user_id}-{action}", payload=body),
    )
    if not res.ok:
        return f"账号风控操作失败：{res.error_message}"
    return f"已对用户 #{user_id} 执行 {action}。"


async def _run_admin_publish_announcement(
    client: BlogV1Client,
    *,
    title: str = "",
    content: str = "",
    announcement_id: int | None = None,
    pinned: bool | None = None,
    config: RunnableConfig | None = None,
) -> str:
    clean_title = title.strip()
    clean_content = content.strip()
    if announcement_id is not None:
        patch: dict[str, object] = {}
        if clean_title:
            patch["title"] = clean_title
        if clean_content:
            patch["content"] = clean_content
        if pinned is not None:
            patch["pinned"] = pinned
        if not patch:
            return "修改公告需至少提供 title、content 或 pinned 之一。"
        res = await client.patch(
            f"/api/v1/admin/announcements/{announcement_id}",
            json_body=patch,
            config=config,
            idempotency_key=make_idempotency_key(
                config, f"announcement-patch-{announcement_id}", payload=patch
            ),
        )
        if not res.ok:
            return f"修改公告 #{announcement_id} 失败：{res.error_message}"
        return f"已更新全站公告 #{announcement_id}。"
    if not clean_title or not clean_content:
        return "发布新公告必须同时提供 title 和 content。"
    body = {"title": clean_title, "content": clean_content}
    res = await client.post(
        "/api/v1/admin/announcements",
        json_body=body,
        config=config,
        idempotency_key=make_idempotency_key(config, "announcement-create", payload=body),
    )
    if not res.ok:
        return f"发布公告失败：{res.error_message}"
    return f"已发布全站公告：《{clean_title}》。"


async def _run_admin_reply_comment(
    client: BlogV1Client,
    *,
    comment_id: int,
    content: str,
    config: RunnableConfig | None = None,
) -> str:
    body = {"content": content.strip()}
    res = await client.post(
        f"/api/v1/admin/comments/{comment_id}/reply",
        json_body=body,
        config=config,
        idempotency_key=make_idempotency_key(
            config, f"comment-reply-{comment_id}", payload=body
        ),
    )
    if not res.ok:
        return f"公开回复评论 #{comment_id} 失败：{res.error_message}"
    data = res.data if isinstance(res.data, dict) else {}
    url = data.get("url") or f"/article/{data.get('note_id', '')}"
    return f"已以站长身份公开回复评论 #{comment_id}（新回复 #{data.get('id')}，[查看]({url})）。"


def build_admin_destructive_tools(client: BlogV1Client) -> list[BaseTool]:
    """Build static Tier 2 high-impact admin tools (always HITL-gated)."""

    async def admin_delete_records(
        resource: DeleteResource,
        ids: list[int],
        config: RunnableConfig,
        tag_level: Literal["one", "two"] | None = None,
    ) -> str:
        return await _run_admin_delete_records(
            client, resource=resource, ids=ids, tag_level=tag_level, config=config
        )

    async def admin_sanction_account(
        user_id: int,
        action: Literal["freeze", "mute", "set_role"],
        config: RunnableConfig,
        role: str = "",
        duration_hours: int | None = None,
    ) -> str:
        return await _run_admin_sanction_account(
            client,
            user_id=user_id,
            action=action,
            role=role,
            duration_hours=duration_hours,
            config=config,
        )

    async def admin_publish_announcement(
        config: RunnableConfig,
        title: str = "",
        content: str = "",
        announcement_id: int | None = None,
        pinned: bool | None = None,
    ) -> str:
        return await _run_admin_publish_announcement(
            client,
            title=title,
            content=content,
            announcement_id=announcement_id,
            pinned=pinned,
            config=config,
        )

    async def admin_reply_comment(
        comment_id: int,
        content: str,
        config: RunnableConfig,
    ) -> str:
        return await _run_admin_reply_comment(
            client, comment_id=comment_id, content=content, config=config
        )

    return [
        StructuredTool.from_function(
            coroutine=admin_delete_records,
            name="admin_delete_records",
            description="永久删除文章/说说/评论/留言/分类/标签/待办/公告/图库（弹确认卡）。",
            args_schema=AdminDeleteRecordsArgs,
        ),
        StructuredTool.from_function(
            coroutine=admin_sanction_account,
            name="admin_sanction_account",
            description="账号风控与角色调整：freeze/mute/set_role（弹确认卡）。",
            args_schema=AdminSanctionAccountArgs,
        ),
        StructuredTool.from_function(
            coroutine=admin_publish_announcement,
            name="admin_publish_announcement",
            description="发布新公告或更新已有公告/置顶（弹确认卡）。",
            args_schema=AdminPublishAnnouncementArgs,
        ),
        StructuredTool.from_function(
            coroutine=admin_reply_comment,
            name="admin_reply_comment",
            description="站长公开回复读者评论并通知对方（弹确认卡）。",
            args_schema=AdminReplyCommentArgs,
        ),
    ]
