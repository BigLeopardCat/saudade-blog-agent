"""Admin high-frequency tools (`/api/v1/admin/*`) — 10 coarse tools."""

from __future__ import annotations

from typing import Any, Literal

from langchain_core.runnables import RunnableConfig
from langchain_core.tools import BaseTool, StructuredTool
from pydantic import BaseModel, Field

from agent.v2.client import BlogV1Client
from agent.v2.tools.admin_destructive import build_admin_destructive_tools
from agent.v2.tools.admin_gallery import build_admin_gallery_tools, fetch_admin_gallery
from agent.v2.tools.admin_image_gen import build_admin_image_gen_tools
from agent.v2.tools.admin_reports import build_admin_report_tools
from agent.v2.tools.me import make_idempotency_key
from agent.v2.tools.public import format_article_card


class AdminOverviewArgs(BaseModel):
    days: int = Field(default=7, ge=1, le=90, description="统计近 N 天访问趋势，默认 7 天。")


class AdminListArgs(BaseModel):
    resource: Literal[
        "articles",
        "talks",
        "comments",
        "guestbook",
        "quota_requests",
        "support_cases",
        "accounts",
        "todos",
        "announcements",
        "gallery",
    ] = Field(
        ...,
        description=(
            "要查看的后台资源列表类型（含说说 talks、额度申请 quota_requests、"
            "客服工单 support_cases、图库 gallery）。"
        ),
    )
    query: str = Field(default="", description="可选关键词过滤（适用于文章、账号、图库）。")
    status: str = Field(
        default="",
        description=(
            "可选过滤条件（文章：public/private/draft；评论/留言/额度申请：pending/approved/rejected/all；"
            "客服工单：waiting_staff/waiting_user/resolved；图库：local/r2/favorite/uncategorized/folder:<目录ID>）。"
        ),
    )
    limit: int = Field(default=20, ge=1, le=50, description="返回条数。")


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


class AdminModerateArgs(BaseModel):
    resource: Literal["comment", "guestbook", "quota_request", "support_case"] = Field(
        ..., description="处理对象：comment/guestbook/quota_request/support_case。"
    )
    action: Literal["approve", "reject", "reply", "resolve", "reopen", "detail"] = Field(
        ...,
        description=(
            "动作：评论/留言/额度用 approve/reject；"
            "工单用 detail/reply/resolve/approve/reject/reopen。"
        ),
    )
    ids: list[int] = Field(..., min_length=1, description="记录编号列表。")
    reason: str = Field(default="", description="驳回理由或工单回复正文。")
    reply_text: str = Field(default="", description="support_case 回复正文。")


class AdminManageTaxonomyArgs(BaseModel):
    resource: Literal["category", "tag"] = Field(..., description="分类或标签。")
    name: str = Field(..., min_length=1, description="新建的分类或标签名称。")
    parent_id: int | None = Field(default=None, description="二级标签可选父标签 ID。")
    color: str = Field(default="", description="可选显示颜色。")


class AdminManageTodoArgs(BaseModel):
    action: Literal["create", "complete", "reopen", "reschedule"] = Field(
        ..., description="待办常规操作（删除请用 admin_delete_records）。"
    )
    text: str = Field(default="", description="create 时的待办内容。")
    todo_id: int | None = Field(default=None, description="单条操作时的待办编号。")
    due_date: str = Field(default="", description="截止日期 YYYY-MM-DD（空串清除）。")


class AdminManageAccountArgs(BaseModel):
    user_id: int = Field(..., gt=0, description="目标用户编号。")
    action: Literal["freeze", "unfreeze", "mute", "unmute", "notify", "reset_quota"] = Field(
        ...,
        description=(
            "账号管理操作：freeze/unfreeze/mute/unmute/notify/reset_quota"
            "（修改角色请用 admin_sanction_account）。"
        ),
    )
    duration_hours: int | None = Field(default=None, ge=1, description="mute 时的禁言小时数。")
    title: str = Field(default="", description="notify 时的通知标题。")
    content: str = Field(default="", description="notify 时的通知正文。")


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


def _format_quota_requests(rows: list[dict[str, Any]]) -> str:
    status_map = {0: "待处理", 1: "已批准", 2: "已驳回"}
    lines: list[str] = []
    for r in rows:
        limit = int(r.get("limit") or 0)
        quota_text = "不限额" if limit == 0 else f"{r.get('used', 0)}/{limit}"
        reason = str(r.get("reason") or "未填理由")[:120]
        note = f" | 备注: {r['note']}" if r.get("note") else ""
        lines.append(
            f"- 申请 #{r.get('id')} [{status_map.get(r.get('status', 0), '?')}] "
            f"用户 #{r.get('user_id')} {r.get('username', '')}（{r.get('nickname', '')}）"
            f" | 当前额度: {quota_text} | 理由: {reason}{note}"
        )
    return "\n".join(lines)


def _format_support_cases(rows: list[dict[str, Any]]) -> str:
    status_map = {"waiting_staff": "待客服处理", "waiting_user": "待用户确认", "resolved": "已解决"}
    kind_map = {"question": "咨询", "ticket": "工单"}
    lines: list[str] = []
    for r in rows:
        rating = r.get("rating")
        rate_str = f" | 评分: {rating}★" if isinstance(rating, int) and rating > 0 else ""
        cat = str(r.get("category") or "").strip()
        cat_str = f" / category: {cat}" if cat else ""
        owner_id = r.get("ownerId", r.get("owner_id", "?"))
        lines.append(
            f"- 工单 #{r.get('id')} [{kind_map.get(str(r.get('kind') or ''), '?')} / "
            f"{status_map.get(str(r.get('status') or ''), '?')}{cat_str}] "
            f"用户 #{owner_id}：**{r.get('subject', '')}**{rate_str}"
        )
    return "\n".join(lines)


def _format_admin_list(resource: str, rows: list[dict[str, Any]]) -> str:
    if not rows:
        return f"后台 {resource} 暂无匹配记录。"
    if resource == "articles":
        return "\n".join(
            f"{format_article_card(r)} [状态: {r.get('status') or 'unknown'}]" for r in rows
        )
    if resource in {"comments", "guestbook"}:
        status_map = {0: "待审", 1: "通过", 2: "驳回"}
        return "\n".join(
            f"- #{r.get('id')} [{status_map.get(r.get('approved', 0), '?')}] "
            f"uid={r.get('user_id')}: {str(r.get('content') or '')[:140]}"
            for r in rows
        )
    if resource == "quota_requests":
        return _format_quota_requests(rows)
    if resource == "support_cases":
        return _format_support_cases(rows)
    if resource == "accounts":
        lines = []
        for r in rows:
            qlim = int(r.get("chat_quota_limit") or 0)
            qstr = "不限额" if qlim == 0 else f"{r.get('chat_quota_used', 0)}/{qlim}"
            lines.append(
                f"- #{r.get('id')} {r.get('username')}（{r.get('nickname')}）"
                f" | 角色: {r.get('role')} | 状态: {'正常' if r.get('status', 0) == 0 else '冻结'}"
                f" | 额度: {qstr}"
                + (f" | 禁言至: {r['muted_until']}" if r.get("muted_until") else "")
            )
        return "\n".join(lines)
    if resource == "todos":
        return "\n".join(
            f"- [{'x' if r.get('done') else ' '}] #{r.get('id')} {r.get('text')}"
            + (f"（截止 {r['due_date']}）" if r.get("due_date") else "")
            for r in rows
        )
    if resource == "talks":
        return "\n".join(
            f"- 说说 #{r.get('id')}"
            + (f" 《{r['title']}》" if r.get("title") else "")
            + f"：{str(r.get('content') or '')[:160]}"
            + (f" ({r['created_at']})" if r.get("created_at") else "")
            for r in rows
        )
    return "\n".join(
        f"- #{r.get('id')} **{r.get('title', '')}**：{str(r.get('content') or '')[:140]}"
        for r in rows
    )


async def _run_admin_overview(
    client: BlogV1Client, *, days: int = 7, config: RunnableConfig | None = None
) -> str:
    res = await client.get("/api/v1/admin/overview", params={"days": days}, config=config)
    if not res.ok:
        return f"读取后台总览失败：{res.error_message}"
    d = res.data if isinstance(res.data, dict) else {}
    avg_rating = d.get("avg_support_rating")
    rated_cnt = d.get("rated_support_count", 0)
    rating_text = (
        f"{avg_rating}★（共 {rated_cnt} 条评价）" if avg_rating is not None else "暂无评分"
    )
    return (
        f"### 站点运营总览（近 {d.get('days', days)} 天）\n"
        f"- 文章：共 {d.get('articles_total', 0)} 篇"
        f"（公开 {d.get('articles_public', 0)} / 私密或草稿 {d.get('articles_draft', 0)}）\n"
        f"- 近 {d.get('days', days)} 天阅读量：{d.get('recent_views', 0)}\n"
        f"- 待处理审核：评论 {d.get('pending_comments', 0)} 条，"
        f"河灯留言 {d.get('pending_guestbook', 0)} 条，"
        f"额度申请 {d.get('pending_quota_requests', 0)} 条\n"
        f"- 客服工单：待回复 {d.get('pending_support_cases', 0)} 条 | 服务评分：{rating_text}\n"
        f"- 注册账号：{d.get('accounts_total', 0)} 个\n"
        f"- 未完成待办：{d.get('open_todos', 0)} 项"
    )


async def _run_admin_list(
    client: BlogV1Client,
    *,
    resource: Literal[
        "articles",
        "talks",
        "comments",
        "guestbook",
        "quota_requests",
        "support_cases",
        "accounts",
        "todos",
        "announcements",
        "gallery",
    ],
    query: str = "",
    status: str = "",
    limit: int = 20,
    config: RunnableConfig | None = None,
) -> str:
    if resource == "gallery":
        return await fetch_admin_gallery(
            client, query=query, status=status, limit=limit, config=config
        )
    if resource == "support_cases":
        res = await client.get(
            "/api/v1/admin/support/cases",
            params={"status": status or None},
            config=config,
        )
        if not res.ok:
            return f"读取后台客服工单失败：{res.error_message}"
        page = res.data if isinstance(res.data, dict) else {}
        raw_items = page.get("items")
        rows = [r for r in raw_items if isinstance(r, dict)] if isinstance(raw_items, list) else []
        return _format_admin_list(resource, rows[:limit])

    endpoint_map: dict[str, tuple[str, dict[str, Any]]] = {
        "quota_requests": (
            "/api/v1/admin/quota-requests",
            {"status": status or "pending", "limit": limit},
        ),
        "comments": (
            "/api/v1/admin/moderation",
            {"resource": "comment", "status": status or None, "limit": limit},
        ),
        "guestbook": (
            "/api/v1/admin/moderation",
            {"resource": "guestbook", "status": status or None, "limit": limit},
        ),
        "articles": (
            "/api/v1/admin/articles",
            {"q": query or None, "status": status or None, "page_size": limit},
        ),
        "talks": ("/api/v1/admin/talks", {"q": query or None, "limit": limit}),
        "accounts": (
            "/api/v1/admin/accounts",
            {"q": query or None, "role": status or None, "limit": limit},
        ),
        "todos": (
            "/api/v1/admin/todos",
            {"include_done": str(status == "all").lower(), "limit": limit},
        ),
        "announcements": ("/api/v1/admin/announcements", {"limit": limit}),
    }
    path, params = endpoint_map[resource]
    res = await client.get(path, params=params, config=config)
    if not res.ok:
        return f"读取后台 {resource} 失败：{res.error_message}"
    rows = [r for r in res.data if isinstance(r, dict)] if isinstance(res.data, list) else []
    return _format_admin_list(resource, rows)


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


async def _run_admin_moderate_quota(
    client: BlogV1Client,
    *,
    action: str,
    ids: list[int],
    reason: str,
    config: RunnableConfig | None,
) -> str:
    if action not in {"approve", "reject"}:
        return "额度申请仅支持 approve（批准并重置额度）或 reject（驳回）。"
    approved = action == "approve"
    results: list[str] = []
    for rid in ids:
        body = {"approved": approved, "reason": reason.strip() or None}
        res = await client.post(
            f"/api/v1/admin/quota-requests/{rid}/review",
            json_body=body,
            config=config,
            idempotency_key=make_idempotency_key(config, f"quota-{action}-{rid}", payload=body),
        )
        if not res.ok:
            results.append(f"- 申请 #{rid} 处理失败：{res.error_message}")
            continue
        data = res.data if isinstance(res.data, dict) else {}
        verb = "已批准并重置额度" if approved else "已驳回"
        who = data.get("name", data.get("user_id"))
        results.append(f"- 申请 #{rid}（用户「{who}」）：{verb}。")
    return "\n".join(results)


async def _run_admin_moderate_support(
    client: BlogV1Client,
    *,
    action: str,
    ids: list[int],
    reply_text: str,
    config: RunnableConfig | None,
) -> str:
    if action == "detail":
        res = await client.get(f"/api/v1/admin/support/cases/{ids[0]}", config=config)
        if not res.ok:
            return f"读取工单 #{ids[0]} 失败：{res.error_message}"
        from agent.v2.tools.me import _format_support_detail

        return _format_support_detail(res.data if isinstance(res.data, dict) else {})
    if action not in {"reply", "resolve", "approve", "reject", "reopen"}:
        return "客服工单仅支持 detail、reply、resolve、approve、reject 或 reopen。"
    results: list[str] = []
    for cid in ids:
        body: dict[str, Any] = {"action": action, "body": reply_text.strip() or None}
        res = await client.post(
            f"/api/v1/admin/support/cases/{cid}/action",
            json_body=body,
            config=config,
            idempotency_key=make_idempotency_key(config, f"sup-{action}-{cid}", payload=body),
        )
        if not res.ok:
            results.append(f"- 工单 #{cid} 操作失败：{res.error_message}")
        elif action == "approve":
            results.append(
                f"- 工单 #{cid} 已批准通过"
                "（若关联外部自动履约服务，结果将自动投递至申请人站内信箱）。"
            )
        elif action == "reject":
            results.append(f"- 工单 #{cid} 已驳回。")
        else:
            results.append(f"- 工单 #{cid} 已完成 `{action}` 操作。")
    return "\n".join(results)


async def _run_admin_moderate(
    client: BlogV1Client,
    *,
    resource: Literal["comment", "guestbook", "quota_request", "support_case"],
    action: Literal["approve", "reject", "delete", "reply", "resolve", "reopen", "detail"],
    ids: list[int],
    reason: str = "",
    reply_text: str = "",
    config: RunnableConfig | None = None,
) -> str:
    if resource == "quota_request":
        return await _run_admin_moderate_quota(
            client, action=action, ids=ids, reason=reason, config=config
        )
    if resource == "support_case":
        return await _run_admin_moderate_support(
            client, action=action, ids=ids, reply_text=reply_text or reason, config=config
        )
    if action not in {"approve", "reject", "delete"}:
        return f"{resource} 仅支持 approve、reject 或 delete。"
    body = {"resource": resource, "action": action, "ids": ids, "reason": reason or None}
    res = await client.post(
        "/api/v1/admin/moderation/actions",
        json_body=body,
        config=config,
        idempotency_key=make_idempotency_key(config, f"mod-{action}", payload=body),
    )
    if not res.ok:
        return f"审核操作失败：{res.error_message}"
    affected = res.data.get("affected", 0) if isinstance(res.data, dict) else 0
    return f"已完成 {resource} `{action}` 审核操作，影响 {affected} 条记录。"


async def _run_admin_taxonomy(
    client: BlogV1Client,
    *,
    resource: Literal["category", "tag"],
    action: Literal["create", "delete"],
    name: str = "",
    target_id: int | None = None,
    parent_id: int | None = None,
    color: str = "",
    config: RunnableConfig | None = None,
) -> str:
    idem = make_idempotency_key(
        config,
        f"tax-{action}",
        payload={
            "resource": resource,
            "name": name,
            "target_id": target_id,
            "parent_id": parent_id,
            "color": color,
        },
    )
    if action == "create":
        res = await client.post(
            f"/api/v1/admin/taxonomy/{resource}",
            json_body={"name": name, "parent_id": parent_id, "color": color or None},
            config=config,
            idempotency_key=idem,
        )
        if not res.ok:
            return f"创建 {resource} 失败：{res.error_message}"
        rid = res.data.get("id") if isinstance(res.data, dict) else None
        return f"已创建 {resource}「{name}」（编号 #{rid}）。"
    if not target_id:
        return "删除分类或标签必须提供 target_id。"
    res = await client.delete(
        f"/api/v1/admin/taxonomy/{resource}/{target_id}", config=config, idempotency_key=idem
    )
    if not res.ok:
        return f"删除 {resource} 失败：{res.error_message}"
    return f"已删除 {resource} #{target_id}。"


async def _run_admin_announcement(
    client: BlogV1Client,
    *,
    action: Literal["create", "delete"],
    title: str = "",
    content: str = "",
    ids: list[int] | None = None,
    config: RunnableConfig | None = None,
) -> str:
    idem = make_idempotency_key(
        config,
        f"ann-{action}",
        payload={"title": title, "content": content, "ids": ids or []},
    )
    if action == "create":
        res = await client.post(
            "/api/v1/admin/announcements",
            json_body={"title": title, "content": content},
            config=config,
            idempotency_key=idem,
        )
        if not res.ok:
            return f"发布公告失败：{res.error_message}"
        aid = res.data.get("id") if isinstance(res.data, dict) else None
        return f"已发布公告「{title}」（编号 #{aid}）。"
    res = await client.delete(
        "/api/v1/admin/announcements",
        json_body={"ids": ids or []},
        config=config,
        idempotency_key=idem,
    )
    if not res.ok:
        return f"删除公告失败：{res.error_message}"
    affected = res.data.get("affected", 0) if isinstance(res.data, dict) else 0
    return f"已删除 {affected} 条公告。"


async def _run_admin_todo(
    client: BlogV1Client,
    *,
    action: Literal["create", "complete", "reopen", "reschedule", "delete"],
    text: str = "",
    todo_id: int | None = None,
    ids: list[int] | None = None,
    due_date: str = "",
    config: RunnableConfig | None = None,
) -> str:
    idem = make_idempotency_key(
        config,
        f"todo-{action}",
        payload={"text": text, "todo_id": todo_id, "ids": ids or [], "due_date": due_date},
    )
    if action == "create":
        res = await client.post(
            "/api/v1/admin/todos",
            json_body={"text": text, "due_date": due_date or None},
            config=config,
            idempotency_key=idem,
        )
        if not res.ok:
            return f"新建待办失败：{res.error_message}"
        tid = res.data.get("id") if isinstance(res.data, dict) else None
        return f"已新建待办 #{tid}：{text}" + (f"（截止 {due_date}）" if due_date else "")
    if action == "delete":
        target_ids = ids or ([todo_id] if todo_id else [])
        res = await client.delete(
            "/api/v1/admin/todos",
            json_body={"ids": target_ids},
            config=config,
            idempotency_key=idem,
        )
        if not res.ok:
            return f"删除待办失败：{res.error_message}"
        affected = res.data.get("affected", 0) if isinstance(res.data, dict) else 0
        return f"已删除 {affected} 项待办。"
    if not todo_id:
        return "更新待办状态或日期必须提供 todo_id。"
    patch_body: dict[str, Any] = {}
    if action == "complete":
        patch_body["done"] = True
    elif action == "reopen":
        patch_body["done"] = False
    elif action == "reschedule":
        patch_body["due_date"] = due_date
    res = await client.patch(
        f"/api/v1/admin/todos/{todo_id}",
        json_body=patch_body,
        config=config,
        idempotency_key=idem,
    )
    if not res.ok:
        return f"更新待办失败：{res.error_message}"
    return f"已更新待办 #{todo_id}（{action}）。"


async def _run_admin_account(
    client: BlogV1Client,
    *,
    user_id: int,
    action: Literal["freeze", "unfreeze", "mute", "unmute", "set_role", "notify", "reset_quota"],
    role: str = "",
    duration_hours: int | None = None,
    title: str = "",
    content: str = "",
    config: RunnableConfig | None = None,
) -> str:
    body = {
        "action": action,
        "role": role or None,
        "duration_hours": duration_hours,
        "title": title or None,
        "content": content or None,
    }
    res = await client.post(
        f"/api/v1/admin/accounts/{user_id}/action",
        json_body=body,
        config=config,
        idempotency_key=make_idempotency_key(
            config, f"acct-{action}", payload={"user_id": user_id, **body}
        ),
    )
    if not res.ok:
        return f"账号操作失败：{res.error_message}"
    if action == "reset_quota":
        return f"已重置用户 #{user_id} 的对话额度，并发送站内通知提醒对方。"
    return f"已对用户 #{user_id} 完成 `{action}` 操作。"


def build_admin_tools(client: BlogV1Client) -> list[BaseTool]:
    """Build the 12 consolidated admin tools with flat schemas."""

    async def admin_overview(config: RunnableConfig, days: int = 7) -> str:
        return await _run_admin_overview(client, days=days, config=config)

    async def admin_list(
        resource: Literal[
            "articles",
            "talks",
            "comments",
            "guestbook",
            "quota_requests",
            "support_cases",
            "accounts",
            "todos",
            "announcements",
            "gallery",
        ],
        config: RunnableConfig,
        query: str = "",
        status: str = "",
        limit: int = 20,
    ) -> str:
        return await _run_admin_list(
            client, resource=resource, query=query, status=status, limit=limit, config=config
        )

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

    async def admin_moderate(
        resource: Literal["comment", "guestbook", "quota_request", "support_case"],
        action: Literal["approve", "reject", "reply", "resolve", "reopen", "detail"],
        ids: list[int],
        config: RunnableConfig,
        reason: str = "",
        reply_text: str = "",
    ) -> str:
        return await _run_admin_moderate(
            client,
            resource=resource,
            action=action,
            ids=ids,
            reason=reason,
            reply_text=reply_text,
            config=config,
        )

    async def admin_manage_taxonomy(
        resource: Literal["category", "tag"],
        name: str,
        config: RunnableConfig,
        parent_id: int | None = None,
        color: str = "",
    ) -> str:
        return await _run_admin_taxonomy(
            client,
            resource=resource,
            action="create",
            name=name,
            target_id=None,
            parent_id=parent_id,
            color=color,
            config=config,
        )

    async def admin_manage_todo(
        action: Literal["create", "complete", "reopen", "reschedule"],
        config: RunnableConfig,
        text: str = "",
        todo_id: int | None = None,
        due_date: str = "",
    ) -> str:
        return await _run_admin_todo(
            client,
            action=action,
            text=text,
            todo_id=todo_id,
            ids=None,
            due_date=due_date,
            config=config,
        )

    async def admin_manage_account(
        user_id: int,
        action: Literal["freeze", "unfreeze", "mute", "unmute", "notify", "reset_quota"],
        config: RunnableConfig,
        duration_hours: int | None = None,
        title: str = "",
        content: str = "",
    ) -> str:
        return await _run_admin_account(
            client,
            user_id=user_id,
            action=action,
            role="",
            duration_hours=duration_hours,
            title=title,
            content=content,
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
            coroutine=admin_overview,
            name="admin_overview",
            description="查看站点后台运营总览（文章、阅读量、待审队列、工单与评分、账号、待办）。",
            args_schema=AdminOverviewArgs,
        ),
        StructuredTool.from_function(
            coroutine=admin_list,
            name="admin_list",
            description="查看后台文章、说说、评论、留言、额度申请、工单、账号、待办、公告或图库列表。",
            args_schema=AdminListArgs,
        ),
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
        StructuredTool.from_function(
            coroutine=admin_moderate,
            name="admin_moderate",
            description=(
                "审核评论/留言/额度申请，以及查看/回复/解决/重开客服工单"
                "（删除请用 admin_delete_records）。"
            ),
            args_schema=AdminModerateArgs,
        ),
        StructuredTool.from_function(
            coroutine=admin_manage_taxonomy,
            name="admin_manage_taxonomy",
            description="创建博客分类或标签（删除请用 admin_delete_records）。",
            args_schema=AdminManageTaxonomyArgs,
        ),
        StructuredTool.from_function(
            coroutine=admin_manage_todo,
            name="admin_manage_todo",
            description="管理博主待办：新建、完成、重开、改期（删除请用 admin_delete_records）。",
            args_schema=AdminManageTodoArgs,
        ),
        StructuredTool.from_function(
            coroutine=admin_manage_account,
            name="admin_manage_account",
            description=(
                "账号常规与风控操作：冻结、解冻、禁言、解除禁言、重置额度、发站内通知"
                "（修改角色请用 admin_sanction_account）。"
            ),
            args_schema=AdminManageAccountArgs,
        ),
        *build_admin_destructive_tools(client),
        *build_admin_gallery_tools(client),
        *build_admin_image_gen_tools(client),
        *build_admin_report_tools(client),
    ]
