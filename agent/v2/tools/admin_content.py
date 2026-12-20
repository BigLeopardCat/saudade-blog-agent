"""Admin content creation & editing tools (articles and talks)."""

from __future__ import annotations

from typing import Any, Literal

from langchain_core.runnables import RunnableConfig
from langchain_core.tools import BaseTool, StructuredTool
from pydantic import BaseModel, Field

from agent.v2.client import BlogV1Client
from agent.v2.tools.me import make_idempotency_key


class AdminManageArticleArgs(BaseModel):
    action: Literal["publish", "unpublish", "pin", "unpin", "set_tags"] = Field(
        ..., description="文章状态动作（删除请用 admin_delete_records）。"
    )
    article_ids: list[int] = Field(..., min_length=1, description="目标文章编号列表。")
    tags: list[str] | None = Field(default=None, description="set_tags 时的标签名称列表。")
    category_id: int | None = Field(default=None, description="可选分类 ID。")


class AdminEditArticleArgs(BaseModel):
    action: Literal["create_draft", "update_article", "patch_article"] = Field(
        ...,
        description=(
            "create_draft（新建草稿）、update_article（整篇更新）或 "
            "patch_article（局部精确替换/文末追加，适合长文微调或插图）。"
        ),
    )
    article_id: int | None = Field(
        default=None, gt=0, description="update_article / patch_article 必填文章编号。"
    )
    title: str = Field(default="", description="文章标题。")
    description: str = Field(default="", description="文章摘要（可选）。")
    content: str = Field(
        default="", description="整篇 Markdown 正文（create_draft/update_article）。"
    )
    find_text: str = Field(default="", description="patch_article 时要精确匹配并替换的原文片段。")
    replace_text: str = Field(default="", description="patch_article 时替换后的新内容。")
    append_content: str = Field(
        default="", description="patch_article 时追加到文章末尾的 Markdown。"
    )
    category_id: int | None = Field(default=None, gt=0, description="可选分类 ID。")
    tags: list[str] | None = Field(default=None, description="可选已有标签名称列表。")


class AdminManageTalkArgs(BaseModel):
    action: Literal["create", "update"] = Field(
        ...,
        description=(
            "说说操作：create（发布新说说）或 update（修改已有说说；"
            "删除请用 admin_delete_records）。"
        ),
    )
    talk_id: int | None = Field(default=None, gt=0, description="update 必填说说编号。")
    title: str = Field(default="", description="说说标题（最多 100 字，可选）。")
    content: str = Field(default="", description="说说正文（1-500 字，create 必填）。")


async def _run_admin_manage_talk(
    client: BlogV1Client,
    *,
    action: Literal["create", "update"],
    talk_id: int | None = None,
    title: str = "",
    content: str = "",
    config: RunnableConfig | None = None,
) -> str:
    if action == "create":
        cleaned = content.strip()
        if not cleaned:
            return "发布说说必须提供非空的 content。"
        body: dict[str, Any] = {"content": cleaned}
        if title.strip():
            body["title"] = title.strip()
        res = await client.post(
            "/api/v1/admin/talks",
            json_body=body,
            config=config,
            idempotency_key=make_idempotency_key(config, "talk-create", payload=body),
        )
        if not res.ok:
            return f"发布说说失败：{res.error_message}"
        tid = res.data.get("id") if isinstance(res.data, dict) else None
        return f"已发布说说 #{tid}：{cleaned[:80]}。"

    if not talk_id or talk_id <= 0:
        return "修改说说必须提供有效的 talk_id。"
    patch_body: dict[str, Any] = {}
    if title != "":
        patch_body["title"] = title.strip()
    if content.strip():
        patch_body["content"] = content.strip()
    if not patch_body:
        return "修改说说至少需要提供 title 或 content 之一。"
    res = await client.patch(
        f"/api/v1/admin/talks/{talk_id}",
        json_body=patch_body,
        config=config,
        idempotency_key=make_idempotency_key(config, f"talk-update-{talk_id}", payload=patch_body),
    )
    if not res.ok:
        return f"修改说说 #{talk_id} 失败：{res.error_message}"
    return f"已更新说说 #{talk_id}。"


async def _run_admin_manage_article(
    client: BlogV1Client,
    *,
    action: Literal["publish", "unpublish", "pin", "unpin", "set_tags", "delete"],
    article_ids: list[int],
    tags: list[str] | None = None,
    category_id: int | None = None,
    config: RunnableConfig | None = None,
) -> str:
    body = {
        "action": action,
        "article_ids": article_ids,
        "tags": tags,
        "category_id": category_id,
    }
    res = await client.post(
        "/api/v1/admin/articles/actions",
        json_body=body,
        config=config,
        idempotency_key=make_idempotency_key(config, f"article-{action}", payload=body),
    )
    if not res.ok:
        return f"文章操作失败：{res.error_message}"
    affected = res.data.get("affected", 0) if isinstance(res.data, dict) else 0
    return f"已完成文章 `{action}` 操作，影响 {affected} 篇文章（目标：{article_ids}）。"


async def _run_patch_article(
    client: BlogV1Client,
    *,
    article_id: int,
    find_text: str,
    replace_text: str,
    append_content: str,
    title: str,
    description: str,
    config: RunnableConfig | None,
) -> str:
    if not find_text and not append_content.strip():
        return "patch_article 至少需要提供 find_text 或 append_content。"
    cur = await client.get(f"/api/v1/admin/articles/{article_id}", config=config)
    if not cur.ok or not isinstance(cur.data, dict):
        return f"读取文章 #{article_id} 原文失败：{cur.error_message}"
    body_text = str(cur.data.get("content") or "")
    if find_text:
        hits = body_text.count(find_text)
        if hits == 0:
            return f"文章 #{article_id} 正文中未找到目标片段，请先调用 read_article 核对原文。"
        if hits > 1:
            return (
                f"目标片段在文章 #{article_id} 中出现了 {hits} 次，请补充更多上下文使匹配唯一。"
            )
        body_text = body_text.replace(find_text, replace_text, 1)
    if append_content.strip():
        sep = "\n\n" if body_text.strip() else ""
        body_text = f"{body_text.rstrip()}{sep}{append_content.strip()}"

    patch: dict[str, Any] = {"content": body_text}
    if title.strip():
        patch["title"] = title.strip()
    if description.strip():
        patch["description"] = description.strip()
    res = await client.patch(
        f"/api/v1/admin/articles/{article_id}",
        json_body=patch,
        config=config,
        idempotency_key=make_idempotency_key(
            config, f"article-patch-{article_id}", payload=patch
        ),
    )
    if not res.ok:
        return f"局部更新文章 #{article_id} 失败：{res.error_message}"
    data = res.data if isinstance(res.data, dict) else {}
    return (
        f"已局部更新文章 #{article_id}《{data.get('title', cur.data.get('title', ''))}》"
        f"（当前共 {len(body_text)} 字）。"
    )


async def _run_create_draft(
    client: BlogV1Client,
    *,
    title: str,
    description: str,
    content: str,
    category_id: int | None,
    tags: list[str] | None,
    config: RunnableConfig | None,
) -> str:
    if not title.strip() or not content.strip():
        return "新建文章草稿必须提供非空的 title 与 content。"
    body: dict[str, Any] = {
        "title": title.strip(),
        "content": content.strip(),
        "description": description.strip() or None,
        "category_id": category_id,
        "tags": tags,
    }
    res = await client.post(
        "/api/v1/admin/articles",
        json_body=body,
        config=config,
        idempotency_key=make_idempotency_key(config, "article-create-draft", payload=body),
    )
    if not res.ok:
        return f"创建文章草稿失败：{res.error_message}"
    data = res.data if isinstance(res.data, dict) else {}
    aid = data.get("id")
    editor = data.get("editor_url") or f"/dashboard/notes/newnote/{aid}"
    return (
        f"已创建文章草稿 #{aid}《{data.get('title', title.strip())}》"
        f"（共 {data.get('content_chars', len(content.strip()))} 字，未公开发布）。"
        f"\n[在后台编辑器查看]({editor})"
    )


async def _run_admin_edit_article(
    client: BlogV1Client,
    *,
    action: Literal["create_draft", "update_article", "patch_article"],
    article_id: int | None = None,
    title: str = "",
    description: str = "",
    content: str = "",
    find_text: str = "",
    replace_text: str = "",
    append_content: str = "",
    category_id: int | None = None,
    tags: list[str] | None = None,
    config: RunnableConfig | None = None,
) -> str:
    if action == "create_draft":
        return await _run_create_draft(
            client,
            title=title,
            description=description,
            content=content,
            category_id=category_id,
            tags=tags,
            config=config,
        )

    if not article_id:
        return "更新文章内容必须提供 article_id。"
    if action == "patch_article":
        return await _run_patch_article(
            client,
            article_id=article_id,
            find_text=find_text,
            replace_text=replace_text,
            append_content=append_content,
            title=title,
            description=description,
            config=config,
        )
    patch: dict[str, Any] = {}
    if title.strip():
        patch["title"] = title.strip()
    if description.strip():
        patch["description"] = description.strip()
    if content.strip():
        patch["content"] = content.strip()
    if category_id is not None:
        patch["category_id"] = category_id
    if tags is not None:
        patch["tags"] = tags
    if not patch:
        return "更新文章至少需要提供 title、description、content、category_id 或 tags 之一。"

    res = await client.patch(
        f"/api/v1/admin/articles/{article_id}",
        json_body=patch,
        config=config,
        idempotency_key=make_idempotency_key(
            config, f"article-edit-{article_id}", payload=patch
        ),
    )
    if not res.ok:
        return f"更新文章 #{article_id} 失败：{res.error_message}"
    data = res.data if isinstance(res.data, dict) else {}
    status = data.get("status") or "draft"
    editor = data.get("editor_url") or f"/dashboard/notes/newnote/{article_id}"
    return (
        f"已更新文章 #{article_id}《{data.get('title', '')}》"
        f"（状态: {status}，共 {data.get('content_chars', 0)} 字）。"
        f"\n[在后台编辑器查看]({editor})"
    )


def build_admin_content_tools(client: BlogV1Client) -> list[BaseTool]:
    """Build admin content management tools (articles and talks)."""

    async def admin_manage_article(
        action: Literal["publish", "unpublish", "pin", "unpin", "set_tags"],
        article_ids: list[int],
        config: RunnableConfig,
        tags: list[str] | None = None,
        category_id: int | None = None,
    ) -> str:
        return await _run_admin_manage_article(
            client,
            action=action,
            article_ids=article_ids,
            tags=tags,
            category_id=category_id,
            config=config,
        )

    async def admin_edit_article(
        action: Literal["create_draft", "update_article", "patch_article"],
        config: RunnableConfig,
        article_id: int | None = None,
        title: str = "",
        description: str = "",
        content: str = "",
        find_text: str = "",
        replace_text: str = "",
        append_content: str = "",
        category_id: int | None = None,
        tags: list[str] | None = None,
    ) -> str:
        return await _run_admin_edit_article(
            client,
            action=action,
            article_id=article_id,
            title=title,
            description=description,
            content=content,
            find_text=find_text,
            replace_text=replace_text,
            append_content=append_content,
            category_id=category_id,
            tags=tags,
            config=config,
        )

    async def admin_manage_talk(
        action: Literal["create", "update"],
        config: RunnableConfig,
        talk_id: int | None = None,
        title: str = "",
        content: str = "",
    ) -> str:
        return await _run_admin_manage_talk(
            client,
            action=action,
            talk_id=talk_id,
            title=title,
            content=content,
            config=config,
        )

    return [
        StructuredTool.from_function(
            coroutine=admin_manage_article,
            name="admin_manage_article",
            description=(
                "文章常规管理：发布、设私、置顶、取消置顶、改标签"
                "（删除请用 admin_delete_records）。"
            ),
            args_schema=AdminManageArticleArgs,
        ),
        StructuredTool.from_function(
            coroutine=admin_edit_article,
            name="admin_edit_article",
            description="文章创作与编辑：新建草稿、整篇更新，或对长文做局部精准替换/文末追加。",
            args_schema=AdminEditArticleArgs,
        ),
        StructuredTool.from_function(
            coroutine=admin_manage_talk,
            name="admin_manage_talk",
            description="说说管理：发布新说说或修改已有说说（删除请用 admin_delete_records）。",
            args_schema=AdminManageTalkArgs,
        ),
    ]
