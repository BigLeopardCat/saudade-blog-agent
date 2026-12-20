"""Admin read-only tools (`/api/v1/admin/overview`, `/api/v1/admin/*` list views)."""

from __future__ import annotations

from typing import Any, Literal

from langchain_core.runnables import RunnableConfig
from langchain_core.tools import BaseTool, StructuredTool
from pydantic import BaseModel, Field

from agent.v2.client import BlogV1Client
from agent.v2.tools.admin_gallery import fetch_admin_gallery
from agent.v2.tools.public import format_article_card

AdminListResource = Literal[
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
]


class AdminOverviewArgs(BaseModel):
    days: int = Field(default=7, ge=1, le=90, description="统计近 N 天访问趋势，默认 7 天。")


class AdminListArgs(BaseModel):
    resource: AdminListResource = Field(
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
    resource: AdminListResource,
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


def build_admin_read_tools(client: BlogV1Client) -> list[BaseTool]:
    """Build read-only admin overview and listing tools."""

    async def admin_overview(config: RunnableConfig, days: int = 7) -> str:
        return await _run_admin_overview(client, days=days, config=config)

    async def admin_list(
        resource: AdminListResource,
        config: RunnableConfig,
        query: str = "",
        status: str = "",
        limit: int = 20,
    ) -> str:
        return await _run_admin_list(
            client, resource=resource, query=query, status=status, limit=limit, config=config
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
    ]
