"""Read-only administrator diagnostics & multi-dimensional traffic/user report tools."""

from __future__ import annotations

from collections import Counter
from typing import Any, Literal

from langchain_core.runnables import RunnableConfig
from langchain_core.tools import BaseTool, StructuredTool
from pydantic import BaseModel, Field

from agent.v2.client import BlogV1Client

_GIB = 1024**3


class AdminDiagnosticsArgs(BaseModel):
    """No arguments required; inspects live blog host metrics and service readiness."""


ReportKind = Literal[
    "users", "notes", "daily", "week", "month", "year", "support", "r2", "catalog"
]


class AdminReportArgs(BaseModel):
    kind: ReportKind = Field(default="notes", description="报表类型。")
    limit: int = Field(default=12, ge=1, le=26, description="期数。")


def _gib(raw: Any) -> float:
    return float(raw or 0) / _GIB


def _fmt_uptime(seconds: int) -> str:
    days, rem = divmod(max(0, seconds), 86400)
    hours, rem = divmod(rem, 3600)
    mins = rem // 60
    return f"{days}天{hours}小时{mins}分" if days else f"{hours}小时{mins}分"


def _format_diagnostics(data: dict[str, Any]) -> str:
    host = data.get("host") or {}
    mem = host.get("memory") or {}
    total_mem = _gib(mem.get("totalBytes"))
    avail_mem = _gib(mem.get("availableBytes"))
    used_mem = max(0.0, total_mem - avail_mem)
    mem_pct = (used_mem / total_mem * 100.0) if total_mem > 0 else 0.0
    swap_total = _gib(mem.get("swapTotalBytes"))
    swap_used = _gib(mem.get("swapUsedBytes"))
    cpu_pct = host.get("cpuPercent")
    cpu_text = f"{float(cpu_pct):.1f}%" if cpu_pct is not None else "采样中"
    load = host.get("load") or []
    load_text = " / ".join(f"{float(x):.2f}" for x in load[:3]) if load else "未知"

    lines = [
        f"**服务器诊断快照**（采样时间：{data.get('observedAt', '-')}）",
        f"- CPU：{host.get('cpuCount', '?')} 核 | 使用率 {cpu_text} | 负载（1/5/15m）：{load_text}",
        f"- 内存：已用 {used_mem:.2f} / {total_mem:.2f} GiB（{mem_pct:.1f}%）"
        + (f" | Swap：{swap_used:.2f} / {swap_total:.2f} GiB" if swap_total > 0 else ""),
        f"- 运行时长：{_fmt_uptime(int(host.get('uptimeSeconds') or 0))}",
    ]
    disks = host.get("disks") or []
    if disks:
        disk_parts: list[str] = []
        for d in disks[:4]:
            dt = _gib(d.get("totalBytes"))
            da = _gib(d.get("availableBytes"))
            du = max(0.0, dt - da)
            pct = (du / dt * 100.0) if dt > 0 else 0.0
            disk_parts.append(f"`{d.get('mount', '/')}` {du:.1f}/{dt:.1f} GiB ({pct:.0f}%)")
        lines.append("- 磁盘：" + "；".join(disk_parts))

    services = data.get("services") or []
    if services:
        svc_text = " | ".join(
            f"{s.get('name', '?')}: **{s.get('state', 'unknown')}**" for s in services
        )
        lines.append(f"- 核心服务：{svc_text}")
    return "\n".join(lines)


def _format_user_report(data: dict[str, Any]) -> str:
    roles = data.get("roleCounts") or []
    role_text = "、".join(f"{r.get('role')}={r.get('count')}" for r in roles) or "无"
    lines = [
        f"**用户活跃报表**（生成于 {data.get('generatedAt', '-')}）",
        f"- 注册用户总数：{data.get('totalUsers', 0)}（角色分布：{role_text}）",
        (
            f"- 活跃人数：近 7 天 {data.get('activeUsers7d', 0)} 人 / "
            f"近 30 天 {data.get('activeUsers30d', 0)} 人"
        ),
        (
            f"- 互动总量：会话 {data.get('totalConversations', 0)} | "
            f"消息 {data.get('totalMessages', 0)} | 评论 {data.get('totalComments', 0)}"
        ),
    ]
    users = data.get("users") or []
    if users:
        lines.append("- 活跃明细（前 10）：")
        for u in users[:10]:
            lines.append(
                f"  - #{u.get('id')} {u.get('name')}（{u.get('role')}）："
                f"消息 {u.get('messages', 0)} / 会话 {u.get('conversations', 0)}"
                f" / 评论 {u.get('comments', 0)} | 最近活跃 {u.get('lastActiveAt') or '-'}"
            )
    return "\n".join(lines)


def _format_notes_report(data: dict[str, Any], *, daily_only: bool) -> str:
    totals = data.get("totals") or {}
    daily = data.get("daily") or []
    if daily_only:
        total_30d = sum(int(row.get("views") or 0) for row in daily)
        lines = [
            f"**近 {len(daily)} 天文章日访问趋势**（合计 {total_30d} 次阅读）",
        ]
        for row in daily[-14:]:
            lines.append(f"- {row.get('date')}: {row.get('views', 0)} 次")
        return "\n".join(lines)

    lines = [
        "**文章流量累计报表**",
        f"- 累计总计：阅读 {totals.get('views', 0)} | 点赞 {totals.get('likes', 0)}"
        f" | 收藏 {totals.get('favorites', 0)} | 评论 {totals.get('comments', 0)}",
    ]
    top_views = data.get("topViews") or data.get("topByViews") or []
    if top_views:
        lines.append("- 累计阅读排行（前 5）：")
        for item in top_views[:5]:
            lines.append(
                f"  - [#{item.get('id')} {item.get('title')}](/article/{item.get('id')})："
                f"阅读 {item.get('views', 0)} / 点赞 {item.get('likes', 0)}"
                f" / 收藏 {item.get('favorites', 0)}"
            )
    if daily:
        recent_7d = sum(int(r.get("views") or 0) for r in daily[-7:])
        recent_30d = sum(int(r.get("views") or 0) for r in daily)
        lines.append(
            f"- 滚动趋势：近 7 天 {recent_7d} 次阅读 / 近 {len(daily)} 天 {recent_30d} 次阅读"
        )
    return "\n".join(lines)


def _format_period_report(kind: str, data: dict[str, Any]) -> str:
    label_map = {"week": "自然周", "month": "自然月", "year": "自然年"}
    periods = data.get("periods") or []
    lines = [f"**文章分期访问报表（按{label_map.get(kind, kind)}，共 {len(periods)} 期）**"]
    for p in periods[:8]:
        top = p.get("top") or []
        top_str = (
            "；热门：" + "、".join(f"《{t.get('title')}》({t.get('views', 0)})" for t in top[:3])
            if top
            else ""
        )
        lines.append(f"- {p.get('label', p.get('key', '-'))}：阅读 {p.get('views', 0)}{top_str}")
    return "\n".join(lines)


def _format_support_report(data: dict[str, Any]) -> str:
    total = int(data.get("total_cases", data.get("totalCases", 0)) or 0)
    waiting_staff = int(data.get("waiting_staff", data.get("waitingStaff", 0)) or 0)
    waiting_user = int(data.get("waiting_user", data.get("waitingUser", 0)) or 0)
    resolved = int(data.get("resolved_cases", data.get("resolvedCases", 0)) or 0)
    cases_7d = int(data.get("cases_7d", data.get("cases7d", 0)) or 0)
    cases_30d = int(data.get("cases_30d", data.get("cases30d", 0)) or 0)
    rated = int(data.get("rated_count", data.get("ratedCount", 0)) or 0)
    avg = data.get("avg_rating", data.get("avgRating"))
    avg_text = f"{float(avg):.2f}★（{rated} 评）" if isinstance(avg, (int, float)) else "暂无评分"
    lines = [
        "**客服工单与满意度统计**",
        f"- 总工单：{total}（待客服 {waiting_staff} / 待用户 {waiting_user} / 已解决 {resolved}）",
        f"- 近期新增：近 7 天 {cases_7d} 单 / 近 30 天 {cases_30d} 单；平均满意度：{avg_text}",
    ]
    cats = data.get("category_counts", data.get("categoryCounts")) or []
    if isinstance(cats, list) and cats:
        cat_parts = [
            f"{c.get('category', 'general')}={c.get('count', 0)}"
            for c in cats[:8]
            if isinstance(c, dict)
        ]
        if cat_parts:
            lines.append("- 分类分布：" + "、".join(cat_parts))
    return "\n".join(lines)


def _format_r2_report(data: dict[str, Any]) -> str:
    enabled = bool(data.get("enabled"))
    configured = bool(data.get("configured"))
    creds = bool(data.get("credentials"))
    bucket = str(data.get("bucket") or "未配置")
    prefix = str(data.get("prefix") or "")
    used = int(data.get("usedBytes", data.get("used_bytes", 0)) or 0)
    limit = int(data.get("limitBytes", data.get("limit_bytes", 0)) or 0)
    err = str(data.get("listError", data.get("list_error")) or "").strip()
    pct = (used / limit * 100.0) if limit > 0 else 0.0
    lines = [
        "**R2 图床存储状态与容量**",
        f"- 状态：enabled={enabled} / configured={configured} / credentials={creds}",
        f"- Bucket：`{bucket}`" + (f"（前缀 `{prefix}`）" if prefix else ""),
        f"- 用量：{_gib(used):.2f} GiB / {_gib(limit):.2f} GiB（{pct:.1f}%）",
    ]
    if err:
        lines.append(f"- 提示：{err}")
    return "\n".join(lines)


def _format_catalog_report(rows: list[dict[str, Any]]) -> str:
    if not rows:
        return "**全站文章覆盖盘点**\n暂无文章记录。"
    pub = sum(1 for r in rows if r.get("is_public"))
    draft = len(rows) - pub
    no_cover = sum(1 for r in rows if not r.get("has_cover"))
    total_views = 0
    cat_counts: Counter[str] = Counter()
    tag_counts: Counter[str] = Counter()
    catalog_lines: list[str] = []

    for r in rows:
        raw_cat = r.get("category")
        cat_name = (
            str(raw_cat.get("name") or "").strip()
            if isinstance(raw_cat, dict)
            else str(raw_cat or "").strip()
        ) or "未分类"
        cat_counts[cat_name] += 1
        raw_tags = r.get("tags")
        tags = (
            [str(t).strip() for t in raw_tags if str(t).strip()]
            if isinstance(raw_tags, list)
            else []
        )
        for t in tags:
            tag_counts[t] += 1
        raw_stats = r.get("stats")
        stats: dict[str, Any] = raw_stats if isinstance(raw_stats, dict) else {}
        views = int(stats.get("views") or 0)
        total_views += views
        st = "公开" if r.get("is_public") else str(r.get("status") or "私密")
        tag_str = ",".join(tags[:4]) if tags else "无标签"
        catalog_lines.append(
            f"- #{r.get('id')} 《{r.get('title') or '未命名'}》"
            f"[{cat_name} | {tag_str} | {st} | 阅{views}]"
        )

    cat_summary = "、".join(f"{k}({v})" for k, v in cat_counts.most_common(12))
    tag_summary = "、".join(f"{k}({v})" for k, v in tag_counts.most_common(15)) or "无"
    lines = [
        f"**全站文章技术覆盖盘点**（共 {len(rows)} 篇：公开 {pub} / 非公开 {draft}，"
        f"无封面 {no_cover}，累计阅读 {total_views}）",
        f"- 分类分布：{cat_summary}",
        f"- 高频标签：{tag_summary}",
        "- 文章清单（紧凑视图）：",
        *catalog_lines[:150],
    ]
    if len(catalog_lines) > 150:
        lines.append(f"…（仅展示前 150 篇，共 {len(catalog_lines)} 篇）")
    return "\n".join(lines)


async def _fetch_article_catalog(
    client: BlogV1Client,
    *,
    config: RunnableConfig | None = None,
    max_pages: int = 6,
) -> str:
    rows: list[dict[str, Any]] = []
    for page in range(1, max_pages + 1):
        res = await client.get(
            "/api/v1/admin/articles",
            params={"page": page, "page_size": 50},
            config=config,
        )
        if not res.ok:
            if page == 1:
                return f"获取全站文章盘点失败：{res.error_message}"
            break
        batch = [r for r in res.data if isinstance(r, dict)] if isinstance(res.data, list) else []
        rows.extend(batch)
        if len(batch) < 50:
            break
    return _format_catalog_report(rows)


def _format_report(kind: str, data: dict[str, Any]) -> str:
    if kind == "users":
        return _format_user_report(data)
    if kind in {"notes", "daily"}:
        return _format_notes_report(data, daily_only=(kind == "daily"))
    if kind == "support":
        return _format_support_report(data)
    if kind == "r2":
        return _format_r2_report(data)
    return _format_period_report(kind, data)


def build_admin_report_tools(client: BlogV1Client) -> list[BaseTool]:
    """Build read-only Tier 0 diagnostics & report tools for administrators."""

    async def admin_diagnostics(config: RunnableConfig) -> str:
        res = await client.get("/api/v1/admin/diagnostics", config=config)
        if not res.ok:
            return f"获取服务器诊断失败：{res.error_message}"
        return _format_diagnostics(res.data if isinstance(res.data, dict) else {})

    async def admin_report(
        config: RunnableConfig,
        kind: ReportKind = "notes",
        limit: int = 12,
    ) -> str:
        if kind == "catalog":
            return await _fetch_article_catalog(client, config=config)
        if kind == "support":
            res = await client.get("/api/v1/admin/stats/support", config=config)
        elif kind == "r2":
            res = await client.get("/api/v1/admin/images/r2", config=config)
        else:
            res = await client.get(
                "/api/v1/admin/reports",
                params={"kind": kind, "limit": limit},
                config=config,
            )
        if not res.ok:
            return f"获取后台报表失败：{res.error_message}"
        return _format_report(kind, res.data if isinstance(res.data, dict) else {})

    return [
        StructuredTool.from_function(
            coroutine=admin_diagnostics,
            name="admin_diagnostics",
            description="查看服务器 CPU/负载/内存/磁盘与核心服务健康（只读）。",
            args_schema=AdminDiagnosticsArgs,
        ),
        StructuredTool.from_function(
            coroutine=admin_report,
            name="admin_report",
            description="查运营报表（含 catalog 全站文章盘点）。",
            args_schema=AdminReportArgs,
        ),
    ]
