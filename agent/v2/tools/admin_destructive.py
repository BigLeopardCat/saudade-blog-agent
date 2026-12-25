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


class AdminDeleteRecordsArgs(BaseModel):
    resource: DeleteResource = Field(
        ...,
        description=(
            "要永久删除的资源类型：article/talk/comment/guestbook/category/tag/"
            "todo/announcement/gallery_folder/gallery_image。"
        ),
    )
    ids: list[int] = Field(..., min_length=1, description="要删除的目标编号列表。")


class AdminSanctionAccountArgs(BaseModel):
    user_id: int = Field(..., gt=0, description="目标用户编号。")
    action: Literal["freeze", "mute", "set_role"] = Field(
        ..., description="高危风控与权限变更动作：freeze（冻结）/mute（禁言）/set_role（改角色）。"
    )
    role: str = Field(default="", description="set_role 时的目标角色（user/zako/admin）。")
    duration_hours: int | None = Field(default=None, ge=1, description="mute 时的禁言小时数。")


class AdminPublishAnnouncementArgs(BaseModel):
    title: str = Field(..., min_length=1, description="公告标题。")
    content: str = Field(..., min_length=1, description="公告正文。")


class AdminReplyCommentArgs(BaseModel):
    comment_id: int = Field(..., gt=0, description="要公开回复的目标评论编号。")
    content: str = Field(
        ..., min_length=1, max_length=300, description="以站长身份公开发布的回复正文（≤300 字）。"
    )


async def _delete_single_id_resources(
    client: BlogV1Client,
    *,
    resource: Literal["category", "tag", "gallery_folder"],
    ids: list[int],
    config: RunnableConfig | None,
) -> str:
    results: list[str] = []
    for target_id in ids:
        if resource == "gallery_folder":
            results.append(
                await _run_admin_manage_gallery(
                    client, action="delete_folder", folder_id=target_id, config=config
                )
            )
            continue
        res = await client.delete(
            f"/api/v1/admin/taxonomy/{resource}/{target_id}",
            config=config,
            idempotency_key=make_idempotency_key(
                config, f"taxonomy-delete-{resource}-{target_id}"
            ),
        )
        if not res.ok:
            results.append(f"删除 {resource} #{target_id} 失败：{res.error_message}")
        else:
            results.append(f"已删除 {resource} #{target_id}。")
    return "\n".join(results)


async def _run_admin_delete_records(
    client: BlogV1Client,
    *,
    resource: DeleteResource,
    ids: list[int],
    config: RunnableConfig | None = None,
) -> str:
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
        return await _delete_single_id_resources(
            client, resource=resource, ids=ids, config=config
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
    return f"删除{label}失败：{res.error_message}" if not res.ok else f"已删除{label}：{ids}。"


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
    title: str,
    content: str,
    config: RunnableConfig | None = None,
) -> str:
    body = {"title": title.strip(), "content": content.strip()}
    res = await client.post(
        "/api/v1/admin/announcements",
        json_body=body,
        config=config,
        idempotency_key=make_idempotency_key(config, "announcement-create", payload=body),
    )
    if not res.ok:
        return f"发布公告失败：{res.error_message}"
    return f"已发布全站公告：《{title.strip()}》。"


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
    ) -> str:
        return await _run_admin_delete_records(client, resource=resource, ids=ids, config=config)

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
        title: str,
        content: str,
        config: RunnableConfig,
    ) -> str:
        return await _run_admin_publish_announcement(
            client, title=title, content=content, config=config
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
            description="永久删除文章、说说、评论、留言、分类、标签、待办、公告或图库目录/图片（高危，弹确认卡）。",
            args_schema=AdminDeleteRecordsArgs,
        ),
        StructuredTool.from_function(
            coroutine=admin_sanction_account,
            name="admin_sanction_account",
            description=(
                "高危账号风控与权限调整：冻结（freeze）、禁言（mute）、修改角色（set_role，弹确认卡；"
                "解冻/解禁/发通知/重置额度请用 admin_manage_account）。"
            ),
            args_schema=AdminSanctionAccountArgs,
        ),
        StructuredTool.from_function(
            coroutine=admin_publish_announcement,
            name="admin_publish_announcement",
            description="向全站公开发布站点公告（高影响，弹确认卡）。",
            args_schema=AdminPublishAnnouncementArgs,
        ),
        StructuredTool.from_function(
            coroutine=admin_reply_comment,
            name="admin_reply_comment",
            description="以站长身份公开回复文章下的某条读者评论并通知对方（高影响，弹确认卡）。",
            args_schema=AdminReplyCommentArgs,
        ),
    ]
