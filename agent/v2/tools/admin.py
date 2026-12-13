"""Admin high-frequency tools (`/api/v1/admin/*`) — 10 coarse tools."""

from __future__ import annotations

from typing import Any, Literal

from langchain_core.runnables import RunnableConfig
from langchain_core.tools import BaseTool, StructuredTool
from pydantic import BaseModel, Field

from agent.v2.client import BlogV1Client
from agent.v2.tools.admin_gallery import build_admin_gallery_tools, fetch_admin_gallery
from agent.v2.tools.admin_reports import build_admin_report_tools
from agent.v2.tools.me import make_idempotency_key
from agent.v2.tools.public import format_article_card


class AdminOverviewArgs(BaseModel):
    days: int = Field(default=7, ge=1, le=90, description="统计近 N 天访问趋势，默认 7 天。")


class AdminListArgs(BaseModel):
    resource: Literal[
        "articles",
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
            "要查看的后台资源列表类型（含额度申请 quota_requests、客服工单 support_cases、"
            "图库 gallery）。"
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
    action: Literal["publish", "unpublish", "pin", "unpin", "set_tags", "delete"] = Field(
        ..., description="文章管理动作。"
    )
    article_ids: list[int] = Field(..., min_length=1, description="目标文章编号列表。")
    tags: list[str] | None = Field(default=None, description="set_tags 时传入标签名称列表。")
    category_id: int | None = Field(default=None, description="可选同时更新的分类 ID。")


class AdminEditArticleArgs(BaseModel):
    action: Literal["create_draft", "update_article"] = Field(
        ...,
        description=(
            "文章编辑动作：create_draft（新建非公开草稿）或 update_article（更新已有文章内容）。"
        ),
    )
    article_id: int | None = Field(
        default=None,
        gt=0,
        description="update_article 时必填的文章编号。",
    )
    title: str = Field(
        default="", description="文章标题（create_draft 必填，update_article 可选）。"
    )
    description: str = Field(default="", description="文章摘要/简介（可选）。")
    content: str = Field(
        default="",
        description="Markdown 正文（create_draft 必填，update_article 传修改后的完整正文）。",
    )
    category_id: int | None = Field(default=None, gt=0, description="可选分类 ID。")
    tags: list[str] | None = Field(default=None, description="可选已有标签名称列表。")


class AdminModerateArgs(BaseModel):
    resource: Literal["comment", "guestbook", "quota_request", "support_case"] = Field(
        ...,
        description="处理对象类型：comment（评论）、guestbook（河灯留言）、quota_request（额度申请）、support_case（客服工单）。",
    )
    action: Literal["approve", "reject", "delete", "reply", "resolve", "reopen", "detail"] = Field(
        ...,
        description=(
            "操作动作：评论/留言用 approve/reject/delete；额度申请用 approve/reject；"
            "客服工单用 detail/reply/resolve/reopen。"
        ),
    )
    ids: list[int] = Field(..., min_length=1, description="记录编号列表。")
    reason: str = Field(default="", description="reject 时的驳回理由，或工单 reply 的回复内容。")
    reply_text: str = Field(default="", description="support_case 执行 reply 时的回复正文。")


class AdminManageTaxonomyArgs(BaseModel):
    resource: Literal["category", "tag"] = Field(..., description="分类或标签。")
    action: Literal["create", "delete"] = Field(..., description="创建或删除。")
    name: str = Field(default="", description="create 时必填的名称。")
    target_id: int | None = Field(default=None, description="delete 时必填的编号。")
    parent_id: int | None = Field(default=None, description="创建二级标签时可选父标签 ID。")
    color: str = Field(default="", description="可选显示颜色。")


class AdminManageAnnouncementArgs(BaseModel):
    action: Literal["create", "delete"] = Field(..., description="发布或删除公告。")
    title: str = Field(default="", description="create 时的公告标题。")
    content: str = Field(default="", description="create 时的公告正文。")
    ids: list[int] = Field(default_factory=list, description="delete 时的公告编号列表。")


class AdminManageTodoArgs(BaseModel):
    action: Literal["create", "complete", "reopen", "reschedule", "delete"] = Field(
        ..., description="待办操作：新建、完成、重开、改期或删除。"
    )
    text: str = Field(default="", description="create 时的待办内容。")
    todo_id: int | None = Field(default=None, description="单条操作时的待办编号。")
    ids: list[int] = Field(default_factory=list, description="delete 时的待办编号列表。")
    due_date: str = Field(default="", description="截止日期 YYYY-MM-DD（空串清除日期）。")


class AdminManageAccountArgs(BaseModel):
    user_id: int = Field(..., gt=0, description="目标用户编号。")
    action: Literal[
        "freeze", "unfreeze", "mute", "unmute", "set_role", "notify", "reset_quota"
    ] = Field(
        ...,
        description="账号管理动作（reset_quota 直接重置该用户的对话额度为上限，无需审批卡）。",
    )
    role: str = Field(default="", description="set_role 时的目标角色（user/zako/admin）。")
    duration_hours: int | None = Field(default=None, ge=1, description="mute 时的禁言小时数。")
    title: str = Field(default="", description="notify 时的通知标题。")
    content: str = Field(default="", description="notify 时的通知正文。")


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
        owner_id = r.get("ownerId", r.get("owner_id", "?"))
        lines.append(
            f"- 工单 #{r.get('id')} [{kind_map.get(str(r.get('kind') or ''), '?')} / "
            f"{status_map.get(str(r.get('status') or ''), '?')}] "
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
    if resource == "quota_requests":
        res = await client.get(
            "/api/v1/admin/quota-requests",
            params={"status": status or "pending", "limit": limit},
            config=config,
        )
    elif resource == "support_cases":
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
    elif resource in {"comments", "guestbook"}:
        res = await client.get(
            "/api/v1/admin/moderation",
            params={
                "resource": "comment" if resource == "comments" else "guestbook",
                "status": status or None,
                "limit": limit,
            },
            config=config,
        )
    elif resource == "articles":
        res = await client.get(
            "/api/v1/admin/articles",
            params={"q": query or None, "status": status or None, "page_size": limit},
            config=config,
        )
    elif resource == "accounts":
        res = await client.get(
            "/api/v1/admin/accounts",
            params={"q": query or None, "role": status or None, "limit": limit},
            config=config,
        )
    elif resource == "todos":
        res = await client.get(
            "/api/v1/admin/todos",
            params={"include_done": str(status == "all").lower(), "limit": limit},
            config=config,
        )
    else:
        res = await client.get(
            "/api/v1/admin/announcements", params={"limit": limit}, config=config
        )

    if not res.ok:
        return f"读取后台 {resource} 失败：{res.error_message}"
    rows = [r for r in res.data if isinstance(r, dict)] if isinstance(res.data, list) else []
    return _format_admin_list(resource, rows)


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


async def _run_admin_edit_article(
    client: BlogV1Client,
    *,
    action: Literal["create_draft", "update_article"],
    article_id: int | None = None,
    title: str = "",
    description: str = "",
    content: str = "",
    category_id: int | None = None,
    tags: list[str] | None = None,
    config: RunnableConfig | None = None,
) -> str:
    if action == "create_draft":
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

    if not article_id:
        return "更新文章内容必须提供 article_id。"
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
    if action not in {"reply", "resolve", "reopen"}:
        return "客服工单仅支持 detail、reply、resolve 或 reopen。"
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
        action: Literal["publish", "unpublish", "pin", "unpin", "set_tags", "delete"],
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
        action: Literal["create_draft", "update_article"],
        config: RunnableConfig,
        article_id: int | None = None,
        title: str = "",
        description: str = "",
        content: str = "",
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
            category_id=category_id,
            tags=tags,
            config=config,
        )

    async def admin_moderate(
        resource: Literal["comment", "guestbook", "quota_request", "support_case"],
        action: Literal["approve", "reject", "delete", "reply", "resolve", "reopen", "detail"],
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
        action: Literal["create", "delete"],
        config: RunnableConfig,
        name: str = "",
        target_id: int | None = None,
        parent_id: int | None = None,
        color: str = "",
    ) -> str:
        return await _run_admin_taxonomy(
            client,
            resource=resource,
            action=action,
            name=name,
            target_id=target_id,
            parent_id=parent_id,
            color=color,
            config=config,
        )

    async def admin_manage_announcement(
        action: Literal["create", "delete"],
        config: RunnableConfig,
        title: str = "",
        content: str = "",
        ids: list[int] | None = None,
    ) -> str:
        return await _run_admin_announcement(
            client, action=action, title=title, content=content, ids=ids, config=config
        )

    async def admin_manage_todo(
        action: Literal["create", "complete", "reopen", "reschedule", "delete"],
        config: RunnableConfig,
        text: str = "",
        todo_id: int | None = None,
        ids: list[int] | None = None,
        due_date: str = "",
    ) -> str:
        return await _run_admin_todo(
            client,
            action=action,
            text=text,
            todo_id=todo_id,
            ids=ids,
            due_date=due_date,
            config=config,
        )

    async def admin_manage_account(
        user_id: int,
        action: Literal[
            "freeze", "unfreeze", "mute", "unmute", "set_role", "notify", "reset_quota"
        ],
        config: RunnableConfig,
        role: str = "",
        duration_hours: int | None = None,
        title: str = "",
        content: str = "",
    ) -> str:
        return await _run_admin_account(
            client,
            user_id=user_id,
            action=action,
            role=role,
            duration_hours=duration_hours,
            title=title,
            content=content,
            config=config,
        )

    return [
        StructuredTool.from_function(
            coroutine=admin_overview,
            name="admin_overview",
            description="查看站点后台运营总览（文章统计、近期阅读量、待审评论/留言/额度申请、待回复工单与评分、账号数、待办数）。",
            args_schema=AdminOverviewArgs,
        ),
        StructuredTool.from_function(
            coroutine=admin_list,
            name="admin_list",
            description="查看后台文章、评论、留言、额度申请、客服工单、账号、待办、公告或图库相册列表。",
            args_schema=AdminListArgs,
        ),
        StructuredTool.from_function(
            coroutine=admin_manage_article,
            name="admin_manage_article",
            description="管理文章：发布/下架/置顶/取消置顶/改标签直接执行，永久删除将弹出确认卡。",
            args_schema=AdminManageArticleArgs,
        ),
        StructuredTool.from_function(
            coroutine=admin_edit_article,
            name="admin_edit_article",
            description="文章创作与润色落盘：新建草稿（不自动发布）或更新已有文章的标题、摘要与正文（直接执行）。",
            args_schema=AdminEditArticleArgs,
        ),
        StructuredTool.from_function(
            coroutine=admin_moderate,
            name="admin_moderate",
            description="处理评论/河灯审核、额度重置申请审批与客服工单查看/回复/解决（审批与工单回复直接执行，删除需确认）。",
            args_schema=AdminModerateArgs,
        ),
        StructuredTool.from_function(
            coroutine=admin_manage_taxonomy,
            name="admin_manage_taxonomy",
            description="创建（直接执行）或删除（需确认）博客分类与标签。",
            args_schema=AdminManageTaxonomyArgs,
        ),
        StructuredTool.from_function(
            coroutine=admin_manage_announcement,
            name="admin_manage_announcement",
            description="发布或删除全站公告（高影响操作，需人工确认）。",
            args_schema=AdminManageAnnouncementArgs,
        ),
        StructuredTool.from_function(
            coroutine=admin_manage_todo,
            name="admin_manage_todo",
            description="管理博主待办：新建/完成/重开/改期直接执行，删除需确认。",
            args_schema=AdminManageTodoArgs,
        ),
        StructuredTool.from_function(
            coroutine=admin_manage_account,
            name="admin_manage_account",
            description="管理用户账号：重置额度、解冻、解除禁言、发送站内通知直接执行；冻结、禁言、变更角色需确认。",
            args_schema=AdminManageAccountArgs,
        ),
        *build_admin_gallery_tools(client),
        *build_admin_report_tools(client),
    ]
