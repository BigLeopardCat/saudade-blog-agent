"""Public visitor tools returning clean, LLM-friendly Markdown (Tier 0)."""

from __future__ import annotations

import asyncio
import inspect
import json
import re
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

from langchain_core.runnables import RunnableConfig
from langchain_core.tools import BaseTool, StructuredTool
from pydantic import BaseModel, Field

from agent.v2.client import BlogV1Client
from agent.v2.state import Role
from agent.v2.tools.playbook import search_business_playbook
from config.settings import settings

# Medium-length articles fit in one tool call; longer ones use outline + multi-section reads.
AUTO_FULL_TEXT_CHARS = 6500
MAX_SECTION_CHARS = 9500

_PUBLIC_ROUTES: dict[str, str] = {
    "home": "/",
    "index": "/",
    "首页": "/",
    "about": "/about",
    "关于": "/about",
    "talk": "/talk",
    "talks": "/talk",
    "说说": "/talk",
    "碎碎念": "/talk",
    "times": "/times",
    "timeline": "/times",
    "archive": "/times",
    "时光轴": "/times",
    "归档": "/times",
    "guestbook": "/guestbook",
    "board": "/guestbook",
    "留言板": "/guestbook",
    "河灯": "/guestbook",
    "support": "/support",
    "faq": "/support",
    "help": "/support",
    "客服": "/support",
    "客服中心": "/support",
    "常见问题": "/support",
    "帮助": "/support",
    "工单": "/support",
    "profile": "/profile",
    "个人中心": "/profile",
    "notices": "/profile?tab=notices",
    "通知": "/profile?tab=notices",
    "公告和通知": "/profile?tab=notices",
    "私密通知": "/profile?tab=notices",
    "inbox": "/profile?tab=mailbox",
    "messages": "/profile?tab=mailbox",
    "mailbox": "/profile?tab=mailbox",
    "站内信": "/profile?tab=mailbox",
    "站内信箱": "/profile?tab=mailbox",
    "收件箱": "/profile?tab=mailbox",
    "信箱": "/profile?tab=mailbox",
    "favorites": "/profile?tab=favorites",
    "我的收藏": "/profile?tab=favorites",
    "收藏": "/profile?tab=favorites",
    "我的留言": "/profile?tab=talks",
    "我的额度": "/profile?tab=quota",
    "对话额度": "/profile?tab=quota",
    "login": "/login",
    "登录": "/login",
}

_IOT_ROUTE = "/device-console/"
_IOT_ALIASES: dict[str, str] = {
    "device-console": _IOT_ROUTE,
    "device_console": _IOT_ROUTE,
    "iot": _IOT_ROUTE,
    "console": _IOT_ROUTE,
    "物联网": _IOT_ROUTE,
    "物联网控制台": _IOT_ROUTE,
    "设备控制台": _IOT_ROUTE,
}

_ADMIN_ROUTES: dict[str, str] = {
    "dashboard": "/dashboard",
    "admin": "/dashboard",
    "后台": "/dashboard",
    "管理后台": "/dashboard",
    "管理首页": "/dashboard",
    "analytics": "/dashboard/analytics",
    "stats": "/dashboard/analytics",
    "数据看板": "/dashboard/analytics",
    "看板": "/dashboard/analytics",
    "统计": "/dashboard/analytics",
    "notes": "/dashboard/notes",
    "文章管理": "/dashboard/notes",
    "newnote": "/dashboard/notes/newnote",
    "new-article": "/dashboard/notes/newnote",
    "写文章": "/dashboard/notes/newnote",
    "新建文章": "/dashboard/notes/newnote",
    "categories": "/dashboard/notes/allcategorize",
    "allcategorize": "/dashboard/notes/allcategorize",
    "分类管理": "/dashboard/notes/allcategorize",
    "tags": "/dashboard/notes/alltags",
    "alltags": "/dashboard/notes/alltags",
    "标签管理": "/dashboard/notes/alltags",
    "comments": "/dashboard/comments",
    "说说管理": "/dashboard/comments",
    "审核": "/dashboard/users?tab=review",
    "留言审核": "/dashboard/users?tab=review",
    "河灯审核": "/dashboard/users?tab=review",
    "评论审核": "/dashboard/users?tab=comment",
    "albums": "/dashboard/albums",
    "图库": "/dashboard/albums",
    "图库管理": "/dashboard/albums",
    "相册": "/dashboard/albums",
    "相册管理": "/dashboard/albums",
    "users": "/dashboard/users",
    "用户管理": "/dashboard/users",
    "quota": "/dashboard/users?tab=quota",
    "额度": "/dashboard/users?tab=quota",
    "额度申请": "/dashboard/users?tab=quota",
    "额度管理": "/dashboard/users?tab=quota",
    "admin-support": "/dashboard/support",
    "客服工作台": "/dashboard/support",
    "后台工单": "/dashboard/support",
    "工单审核": "/dashboard/support",
    "工单管理": "/dashboard/support",
    "announcement": "/dashboard/announcement",
    "公告管理": "/dashboard/announcement",
    "usercontrol": "/dashboard/usercontrol",
    "站点设置": "/dashboard/usercontrol",
    "账号管理": "/dashboard/usercontrol",
    "权限管理": "/dashboard/usercontrol",
}

_PUBLIC_EXACT_PATHS = frozenset(urlsplit(v).path for v in _PUBLIC_ROUTES.values())
_ADMIN_EXACT_PATHS = frozenset(urlsplit(v).path for v in _ADMIN_ROUTES.values())
_PUBLIC_DYNAMIC_PATTERNS = (
    re.compile(r"^/article/[1-9]\d*$"),
    re.compile(r"^/category/[1-9]\d*$"),
)
_ADMIN_DYNAMIC_PATTERNS = (re.compile(r"^/dashboard/notes/newnote/\d+$"),)


class SearchArticlesArgs(BaseModel):
    query: str = Field(default="", description="关键词。")
    category_id: int | None = Field(default=None, description="分类ID。")
    tag: str = Field(default="", description="标签名。")
    sort_by: Literal["latest", "views", "likes"] = Field(
        default="latest", description="latest/views/likes。"
    )
    limit: int = Field(default=5, ge=1, le=20, description="条数。")


class ReadArticleArgs(BaseModel):
    article_id: int = Field(..., gt=0, description="文章编号。")
    mode: Literal["auto", "outline", "full"] = Field(
        default="auto", description="auto/outline/full。"
    )
    section_title: str = Field(default="", description="按章节标题精读。")
    char_offset: int = Field(default=0, ge=0, description="无标题长文分段偏移量(每次≤8000字)。")


class BrowseSiteArgs(BaseModel):
    resource: Literal[
        "all", "about", "taxonomy", "announcements", "talks", "guestbook", "faq", "tours", "kb"
    ] = Field(default="all", description="站点资源类型。")
    query: str = Field(default="", description="kb关键词。")
    limit: int = Field(default=8, ge=1, le=20, description="条数。")


class PageActionArgs(BaseModel):
    action: Literal["navigate", "theme", "effect", "scroll", "fishing", "tour"] = Field(
        ..., description="navigate/theme/effect/scroll/fishing/tour。"
    )
    target: str = Field(
        ..., description="路径、dark/light/toggle、sakura/rain/snow/off、top/bottom、open或导览ID。"
    )


def format_article_card(card: dict[str, Any]) -> str:
    """Format an aggregated ArticleCard into concise Markdown for the LLM."""
    aid = card.get("id")
    title = card.get("title") or "未命名文章"
    url = card.get("url") or f"/article/{aid}"
    cat = card.get("category")
    cat_name = cat.get("name") if isinstance(cat, dict) else None
    tags = card.get("tags") if isinstance(card.get("tags"), list) else []
    raw_stats = card.get("stats")
    stats: dict[str, Any] = raw_stats if isinstance(raw_stats, dict) else {}
    views = stats.get("views", 0)
    likes = stats.get("likes", 0)
    comments = stats.get("comments", 0)

    meta_parts: list[str] = []
    if card.get("is_top"):
        meta_parts.append("置顶")
    if cat_name:
        meta_parts.append(f"分类: {cat_name}")
    if tags:
        meta_parts.append(f"标签: {', '.join(str(t) for t in tags[:6])}")
    meta_parts.append(f"浏览 {views} / 点赞 {likes} / 评论 {comments}")
    summary = str(card.get("summary") or "").strip()

    line = f"- [#{aid} {title}]({url})（{' | '.join(meta_parts)}）"
    return f"{line}\n  摘要：{summary}" if summary else line


def _index_markdown_headings(lines: Sequence[str]) -> list[tuple[int, int, str, str]]:
    headings: list[tuple[int, int, str, str]] = []
    stack: list[tuple[int, str]] = []
    in_fence = False
    for idx, line in enumerate(lines):
        stripped = line.strip()
        if stripped.startswith(("```", "~~~")):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        match = re.match(r"^(#{1,6})\s+(.+?)\s*#*\s*$", stripped)
        if not match:
            continue
        level = len(match.group(1))
        heading = " ".join(match.group(2).strip().lower().split())
        while stack and stack[-1][0] >= level:
            stack.pop()
        stack.append((level, heading))
        headings.append((idx, level, heading, " > ".join(h for _, h in stack)))
    return headings


def extract_section(markdown: str, section_title: str) -> str | None:
    """Extract a Markdown heading subtree matching `section_title` or `"Parent > Child"` path."""
    needle = " ".join(section_title.strip().lower().split())
    if not needle:
        return None
    path_parts = [p.strip() for p in re.split(r"\s*>\s*", needle) if p.strip()]
    leaf_needle = path_parts[-1] if path_parts else needle
    normalized_path = " > ".join(path_parts)

    lines = markdown.splitlines()
    headings = _index_markdown_headings(lines)
    chosen: tuple[int, int] | None = None
    if len(path_parts) > 1:
        chosen = next(
            ((idx, lvl) for idx, lvl, _h, path in headings if normalized_path in path),
            None,
        )
    if chosen is None:
        chosen = next(
            (
                (idx, lvl)
                for idx, lvl, h, path in headings
                if leaf_needle in h or needle in path
            ),
            None,
        )
    if chosen is None:
        return None

    start_idx, start_level = chosen
    end_idx = next(
        (idx for idx, lvl, _h, _p in headings if idx > start_idx and lvl <= start_level),
        len(lines),
    )
    return "\n".join(lines[start_idx:end_idx]).strip()


def _extract_requested_sections(content: str, section_title: str) -> tuple[str | None, list[str]]:
    requested = [
        p.strip() for p in re.split(r"[,，;；]+", section_title.strip()) if p.strip()
    ][:3]
    chunks: list[str] = []
    missing: list[str] = []
    for title_item in requested:
        sec = extract_section(content, title_item)
        if sec:
            chunks.append(sec)
        else:
            missing.append(title_item)
    return ("\n\n---\n\n".join(chunks) if chunks else None), missing


def _format_outline(headings: list[dict[str, Any]]) -> str:
    if not headings:
        return "（本文未划分二级标题）"
    return "\n".join(
        f"{'  ' * max(0, int(h.get('level', 1)) - 1)}- {h.get('title', '')}"
        for h in headings[:40]
    )


def _fmt_taxonomy_item(item: dict[str, Any], *, level: str = "") -> str:
    parts: list[str] = []
    if item.get("id") is not None:
        parts.append(f"#{item.get('id')}")
    if level:
        parts.append(f"level={level}")
    if item.get("color"):
        parts.append(str(item.get("color")))
    suffix = f"({', '.join(parts)})" if parts else ""
    return f"{item.get('name')}{suffix}"


def _format_site_overview(data: dict[str, Any]) -> str:
    sections: list[str] = []
    about = data.get("about")
    if isinstance(about, dict) and about:
        lines = [f"- {k}: {v}" for k, v in list(about.items())[:20] if str(v).strip()]
        if lines:
            sections.append("### 站点与作者信息\n" + "\n".join(lines))

    taxonomy = data.get("taxonomy")
    if isinstance(taxonomy, dict):
        cats = taxonomy.get("categories") or []
        cat_text = "、".join(_fmt_taxonomy_item(c) for c in cats) or "无"
        tag_groups = taxonomy.get("tags") or []
        tag_lines = []
        for g in tag_groups:
            glabel = _fmt_taxonomy_item(g, level="one")
            children = "、".join(
                _fmt_taxonomy_item(c, level="two") for c in (g.get("children") or [])
            )
            tag_lines.append(f"- {glabel}: {children}" if children else f"- {glabel}")
        sections.append(
            f"### 分类与标签\n分类：{cat_text}\n"
            + ("\n".join(tag_lines) if tag_lines else "标签：无")
        )

    for key, label in (
        ("announcements", "最新公告"),
        ("talks", "最新说说"),
        ("guestbook", "最新河灯留言"),
    ):
        rows = data.get(key)
        if isinstance(rows, list):
            if not rows:
                sections.append(f"### {label}\n暂无记录。")
            else:
                lines = []
                for r in rows:
                    title = f"**{r['title']}** — " if r.get("title") else ""
                    author = f"（{r['author']}）" if r.get("author") else ""
                    body = str(r.get("content") or "").strip().replace("\n", " ")[:180]
                    lines.append(f"- #{r.get('id')} {title}{body}{author}")
                sections.append(f"### {label}\n" + "\n".join(lines))

    return "\n\n".join(sections) if sections else "未查到站点信息。"


def _describe_available_routes(*, is_admin: bool, iot_enabled: bool) -> str:
    routes = [
        "/（首页）",
        "/about（关于）",
        "/talk（说说）",
        "/times（时光轴）",
        "/guestbook（留言板）",
        "/support（客服与常见问题）",
        "/profile（个人中心与站内信箱）",
        "/article/<id>（文章详情）",
        "/category/<id>（分类页）",
        "/login（登录）",
    ]
    if iot_enabled:
        routes.append("/device-console/（物联网控制台）")
    if is_admin:
        routes.extend([
            "/dashboard（管理首页）",
            "/dashboard/analytics（数据看板）",
            "/dashboard/notes（文章管理）",
            "/dashboard/notes/newnote（新建文章）",
            "/dashboard/notes/allcategorize（分类管理）",
            "/dashboard/notes/alltags（标签管理）",
            "/dashboard/comments（说说管理）",
            "/dashboard/albums（相册管理）",
            "/dashboard/users（用户、评论审核与额度管理）",
            "/dashboard/support（客服工单工作台）",
            "/dashboard/announcement（公告管理）",
            "/dashboard/usercontrol（站点设置与 R2 存储）",
        ])
    return "、".join(routes)


def _resolve_named_route(
    lowered: str,
    *,
    is_admin: bool,
    iot_enabled: bool,
) -> tuple[str | None, str] | None:
    if lowered in _PUBLIC_ROUTES:
        return _PUBLIC_ROUTES[lowered], "ok"
    if lowered in _IOT_ALIASES:
        return (_IOT_ROUTE, "ok") if iot_enabled else (None, "iot_disabled")
    if lowered in _ADMIN_ROUTES:
        return (_ADMIN_ROUTES[lowered], "ok") if is_admin else (None, "admin_forbidden")
    return None


def _resolve_navigation_path(
    target: str,
    *,
    is_admin: bool = False,
    iot_enabled: bool = True,
) -> tuple[str | None, str]:
    """Resolve and strictly authorize an internal blog route."""
    cleaned = target.strip()
    if not cleaned:
        return None, "invalid"

    named = _resolve_named_route(cleaned.lower(), is_admin=is_admin, iot_enabled=iot_enabled)
    if named is not None:
        return named

    if not cleaned.startswith("/") or cleaned.startswith("//") or ".." in cleaned:
        return None, "invalid"

    parsed = urlsplit(cleaned)
    if parsed.scheme or parsed.netloc:
        return None, "invalid"

    suffix = f"?{parsed.query}" if parsed.query else ""
    if parsed.fragment:
        suffix += f"#{parsed.fragment}"

    if parsed.path in {"/device-console", "/device-console/"}:
        return (f"{_IOT_ROUTE}{suffix}", "ok") if iot_enabled else (None, "iot_disabled")

    normalized = "/" if parsed.path == "/" else parsed.path.rstrip("/")
    if normalized in _PUBLIC_EXACT_PATHS or any(
        p.match(normalized) for p in _PUBLIC_DYNAMIC_PATTERNS
    ):
        return f"{normalized}{suffix}", "ok"

    if normalized in _ADMIN_EXACT_PATHS or any(
        p.match(normalized) for p in _ADMIN_DYNAMIC_PATTERNS
    ):
        return (f"{normalized}{suffix}", "ok") if is_admin else (None, "admin_forbidden")

    return None, "invalid"


def _format_semantic_hit(
    hit: dict[str, Any],
    card_by_id: dict[int, dict[str, Any]],
) -> str | None:
    hid = hit.get("id")
    if not isinstance(hid, int) or hid <= 0:
        return None
    card = card_by_id.get(hid)
    title = str(hit.get("title") or f"文章 #{hid}")
    head = (
        format_article_card(card)
        if card is not None
        else f"- [#{hid} {title}](/article/{hid})（混合检索命中）"
    )
    extra: list[str] = []
    section_path = str(hit.get("section_path") or "").strip()
    if section_path:
        extra.append(f"  命中章节：{section_path}")
    snippet = str(hit.get("snippet") or "").strip().replace("\n", " ")[:220]
    if snippet:
        extra.append(f"  相关片段：{snippet}")
    return "\n".join([head, *extra])


def _append_semantic_hits(
    hits: list[dict[str, Any]],
    card_by_id: dict[int, dict[str, Any]],
    seen_ids: set[int],
    lines: list[str],
    limit: int,
    *,
    require_public_card: bool = False,
) -> None:
    for hit in hits:
        hid = hit.get("id")
        if not isinstance(hid, int) or hid in seen_ids or len(lines) >= limit:
            continue
        if require_public_card and hid not in card_by_id:
            continue
        rendered = _format_semantic_hit(hit, card_by_id)
        if rendered:
            seen_ids.add(hid)
            lines.append(rendered)


def _supports_scoped_semantic(semantic_search: Callable[..., Any]) -> bool:
    from agent.v2.persistence import default_semantic_search

    if semantic_search is default_semantic_search:
        return True
    try:
        params = inspect.signature(semantic_search).parameters
    except (TypeError, ValueError):
        return False
    return "category_id" in params and "tag" in params


async def _invoke_semantic_search(
    semantic_search: Callable[..., Any],
    query: str,
    limit: int,
    *,
    category_id: int | None = None,
    tag: str = "",
) -> list[dict[str, Any]]:
    from agent.v2.persistence import async_semantic_search, default_semantic_search

    if semantic_search is default_semantic_search:
        return await async_semantic_search(query, limit, category_id=category_id, tag=tag)
    kwargs: dict[str, Any] = {}
    if _supports_scoped_semantic(semantic_search):
        kwargs["category_id"] = category_id
        kwargs["tag"] = tag
    if inspect.iscoroutinefunction(semantic_search):
        res = await semantic_search(query, limit, **kwargs)
    else:
        res = await asyncio.to_thread(semantic_search, query, limit, **kwargs)
    return res if isinstance(res, list) else []


async def _hydrate_missing_cards(
    client: BlogV1Client,
    hits: list[dict[str, Any]],
    card_by_id: dict[int, dict[str, Any]],
    *,
    config: RunnableConfig | None = None,
) -> bool:
    missing_ids: list[int] = []
    for hit in hits:
        hid = hit.get("id")
        if isinstance(hid, int) and hid > 0 and hid not in card_by_id and hid not in missing_ids:
            missing_ids.append(hid)
    if not missing_ids:
        return True
    batch = missing_ids[:20]
    res = await client.get(
        "/api/v1/public/articles",
        params={"ids": ",".join(str(i) for i in batch), "page_size": len(batch)},
        config=config,
    )
    if res.ok and isinstance(res.data, list):
        for card in res.data:
            if isinstance(card, dict) and isinstance(card.get("id"), int):
                card_by_id[int(card["id"])] = card
        return True
    return False


async def _run_search_articles(
    client: BlogV1Client,
    semantic_search: Callable[[str, int], Any] | None,
    *,
    query: str = "",
    category_id: int | None = None,
    tag: str = "",
    sort_by: Literal["latest", "views", "likes"] = "latest",
    limit: int = 5,
    config: RunnableConfig | None = None,
) -> str:
    cleaned_query = query.strip()
    cleaned_tag = tag.strip()
    has_scoped_filter = category_id is not None or bool(cleaned_tag)
    scoped_semantic_ok = (
        semantic_search is not None and _supports_scoped_semantic(semantic_search)
    )
    can_use_semantic = bool(
        cleaned_query
        and semantic_search is not None
        and (not has_scoped_filter or scoped_semantic_ok)
    )
    rag_first = bool(can_use_semantic and sort_by == "latest")
    list_coro = client.get(
        "/api/v1/public/articles",
        params={
            "q": cleaned_query or None,
            "category_id": category_id,
            "tag": cleaned_tag or None,
            "sort": sort_by,
            "page": 1,
            "page_size": limit,
        },
        config=config,
    )
    if rag_first and semantic_search is not None:
        res, semantic_hits = await asyncio.gather(
            list_coro,
            _invoke_semantic_search(
                semantic_search,
                cleaned_query,
                limit,
                category_id=category_id,
                tag=cleaned_tag,
            ),
        )
    else:
        res = await list_coro
        semantic_hits = None
    if not res.ok:
        return f"查询文章失败：{res.error_message}"

    items: list[dict[str, Any]] = res.data if isinstance(res.data, list) else []
    card_by_id = {int(c["id"]): c for c in items if isinstance(c.get("id"), int)}
    hydrated = False
    if semantic_hits:
        hydrated = await _hydrate_missing_cards(client, semantic_hits, card_by_id, config=config)

    lines: list[str] = []
    seen_ids: set[int] = set()

    if semantic_hits is not None:
        _append_semantic_hits(
            semantic_hits,
            card_by_id,
            seen_ids,
            lines,
            limit,
            require_public_card=hydrated,
        )

    for card in items:
        cid = card.get("id")
        if isinstance(cid, int) and cid not in seen_ids and len(lines) < limit:
            seen_ids.add(cid)
            lines.append(format_article_card(card))

    # Only fall back to semantic search when scoped filters are supported or absent.
    if (
        can_use_semantic
        and semantic_search is not None
        and not rag_first
        and len(lines) < limit
    ):
        fallback_hits = await _invoke_semantic_search(
            semantic_search,
            cleaned_query,
            limit,
            category_id=category_id,
            tag=cleaned_tag,
        )
        if fallback_hits:
            fb_hydrated = await _hydrate_missing_cards(
                client, fallback_hits, card_by_id, config=config
            )
            _append_semantic_hits(
                fallback_hits,
                card_by_id,
                seen_ids,
                lines,
                limit,
                require_public_card=fb_hydrated,
            )

    if not lines:
        return f"未找到匹配的文章（检索条件：query={query!r}, tag={tag!r}）。"
    total = max(int((res.meta or {}).get("total", len(items))), len(lines))
    return (
        f"共找到 {total} 篇相关公开文章（展示前 {len(lines)} 篇）：\n"
        + "\n".join(lines)
        + "\n（注：以上仅含标题与简短摘要；回答某篇具体内容、观点或评价前，"
        "务必先调 `read_article` 读正文。）"
    )


async def _run_read_article(
    client: BlogV1Client,
    *,
    article_id: int,
    mode: Literal["auto", "outline", "full"] = "auto",
    section_title: str = "",
    char_offset: int = 0,
    is_admin: bool = False,
    config: RunnableConfig | None = None,
) -> str:
    endpoint = (
        f"/api/v1/admin/articles/{article_id}"
        if is_admin
        else f"/api/v1/public/articles/{article_id}"
    )
    res = await client.get(endpoint, config=config)
    if not res.ok:
        return f"读取文章 #{article_id} 失败：{res.error_message}"

    data = res.data if isinstance(res.data, dict) else {}
    header = format_article_card(data)
    status = str(data.get("status") or "").strip()
    editor_url = str(data.get("editor_url") or "").strip()
    if is_admin and status:
        extra = f" [状态: {status}]"
        if editor_url:
            extra += f"（[后台编辑]({editor_url})）"
        header = f"{header}{extra}"
    content = str(data.get("content") or "")
    raw_headings = data.get("headings")
    headings: list[dict[str, Any]] = (
        [h for h in raw_headings if isinstance(h, dict)]
        if isinstance(raw_headings, list)
        else []
    )

    if section_title.strip():
        extracted, missing = _extract_requested_sections(content, section_title)
        if extracted:
            start = min(char_offset, len(extracted))
            end = min(len(extracted), start + MAX_SECTION_CHARS)
            clipped = extracted[start:end]
            miss_note = f"\n\n（未找到章节：{'、'.join(missing)}）" if missing else ""
            if end < len(extracted):
                suffix = (
                    f"\n\n（章节已展示第 {start}–{end} 字 / 共 {len(extracted)} 字；"
                    f"可传 char_offset={end} 继续阅读本节）"
                )
            elif start > 0:
                suffix = (
                    f"\n\n（章节已展示第 {start}–{end} 字 / 共 {len(extracted)} 字，本节已完）"
                )
            else:
                suffix = ""
            return f"{header}\n\n---\n{clipped}{miss_note}{suffix}"
        return (
            f"{header}\n\n未找到匹配「{section_title}」的章节。本文目录如下：\n"
            + _format_outline(headings)
        )

    if char_offset > 0 or mode == "full" or len(content) <= AUTO_FULL_TEXT_CHARS:
        start = min(char_offset, len(content))
        end = min(len(content), start + MAX_SECTION_CHARS)
        clipped = content[start:end]
        if end < len(content):
            suffix = (
                f"\n\n（已展示第 {start}–{end} 字 / 共 {len(content)} 字；"
                f"可传 section_title 或 char_offset={end} 继续向后阅读）"
            )
        elif start > 0:
            suffix = f"\n\n（已展示第 {start}–{end} 字 / 共 {len(content)} 字，已至文末）"
        else:
            suffix = ""
        return f"{header}\n\n---\n{clipped}{suffix}"

    intro = content[:1200].strip()
    return (
        f"{header}\n\n文章全文共 {len(content)} 字，已为你返回目录与开头概览。"
        "如需精读某一部分，请再次调用 `read_article` 并传入 `section_title`"
        "（或 `mode='full'` + `char_offset`）：\n\n"
        f"### 目录\n{_format_outline(headings)}\n\n### 开头摘录\n{intro}"
    )


def format_extension_catalog(topics: Sequence[Mapping[str, Any]]) -> str:
    """Build a compact L1 capability index from extension FAQ topics carrying `category`."""
    entries: list[str] = []
    seen: set[str] = set()
    for topic in topics:
        cat = str(topic.get("category") or "").strip().lower()
        question = str(topic.get("question") or "").strip()
        if not cat or not question or cat in seen:
            continue
        seen.add(cat)
        label = question.rstrip("？?。！!").strip()[:48]
        entries.append(f"{label}（category={cat}）")
        if len(entries) >= 12:
            break
    return "、".join(entries)


def _format_faq_topics(rows: list[dict[str, Any]]) -> str:
    if not rows:
        return "当前暂无常见问题条目，可前往 [常见问题页](/support) 查看。"
    lines = ["### 常见问题（自主查询）"]
    for item in rows:
        q = str(item.get("question") or "").strip()
        a = str(item.get("answer") or "").strip()
        href = str(item.get("href") or "/support").strip()
        cat = str(item.get("category") or "").strip()
        cat_tag = f" [category: {cat}]" if cat else ""
        lines.append(f"- **{q}**{cat_tag}：{a}（[相关页面]({href})）")
    lines.append("\n也可以直接前往 [常见问题与客服中心](/support) 浏览。")
    return "\n".join(lines)


_DEFAULT_TOUR_MANIFEST: dict[str, Any] = {
    "manifestVersion": "2026.12.26",
    "whatsNew": {
        "version": "2026.12.26-dredge-tour",
        "tourId": "whats-new-latest",
        "audience": ["visitor", "user", "admin"],
        "title": "泠月喵互动导览 & 同心环钓鱼升级啦！",
        "summary": (
            "新增交互式聚光灯导览、渔帆暗涌式 3–5 环同心圆盘钓鱼"
            "（螃蟹复仇 + 可点开鱼篓/猫顺走面板 + 全站三榜）与帮助中心私密通知。"
        ),
    },
    "tours": [
        {
            "id": "onboarding-visitor",
            "audience": ["visitor", "user", "admin"],
            "title": "30 秒逛遍博客",
            "summary": "认识导航栏、全站搜索、昼夜主题、泠月喵助手、同心环钓鱼与帮助中心。",
        },
        {
            "id": "onboarding-user",
            "audience": ["user", "admin"],
            "title": "登录用户与个人中心",
            "summary": (
                "介绍个人中心六大面板（设置/收藏/私密通知/站内信/对话额度）、"
                "管理员双击头像进后台、助手进阶与工单中心。"
            ),
        },
        {
            "id": "onboarding-admin",
            "audience": ["admin"],
            "title": "管理后台全功能速览",
            "summary": (
                "覆盖后台自适应侧栏、文章/图库/AI生图、数据报表、客服工单审批、"
                "用户审核、双击头像快捷入口与站长级泠月喵。"
            ),
        },
        {
            "id": "whats-new-latest",
            "audience": ["visitor", "user", "admin"],
            "title": "最新功能巡览",
            "summary": "高亮展示升级后的同心环钓鱼抢鱼、交互式导览与帮助中心私密通知升级。",
        },
        {
            "id": "task-uc-notices",
            "kind": "task",
            "audience": ["user", "admin"],
            "title": "查看公告与私密通知",
            "summary": "2 步直达个人中心「公告和通知」查看未读与私密通知。",
        },
        {
            "id": "task-uc-quota",
            "kind": "task",
            "audience": ["user", "admin"],
            "title": "查看与申请重置对话额度",
            "summary": "2 步直达个人中心「对话额度」查看余额并申请重置。",
        },
        {
            "id": "task-uc-mailbox",
            "kind": "task",
            "audience": ["user", "admin"],
            "title": "收发站内信箱",
            "summary": "2 步直达个人中心「站内信箱」查看收件箱与写信。",
        },
        {
            "id": "task-submit-ticket",
            "kind": "task",
            "audience": ["visitor", "user", "admin"],
            "title": "查 FAQ 与发起私有工单",
            "summary": "2 步进入「帮助与支持」筛选 FAQ 或提交私有工单。",
        },
        {
            "id": "task-admin-write",
            "kind": "task",
            "audience": ["admin"],
            "title": "后台新建与管理文章",
            "summary": "2 步进入后台「笔记」新建/编辑文章与分类标签。",
        },
        {
            "id": "task-admin-support",
            "kind": "task",
            "audience": ["admin"],
            "title": "后台审核工单与扩展申请",
            "summary": "2 步进入后台「帮助与支持」工单审批台。",
        },
    ],
}

_tour_cache: tuple[str, float, dict[str, Any]] | None = None


def _role_audience(role: Role) -> str:
    if role.is_admin:
        return "admin"
    if role is Role.USER:
        return "user"
    return "visitor"


def _load_tour_manifest() -> dict[str, Any]:
    """Load site tours & what's-new manifest from optional runtime JSON file with mtime cache."""
    global _tour_cache
    raw_path = (settings.site_tours_file or "").strip()
    if not raw_path:
        return _DEFAULT_TOUR_MANIFEST
    path = Path(raw_path)
    try:
        mtime = path.stat().st_mtime
        if _tour_cache and _tour_cache[0] == raw_path and _tour_cache[1] == mtime:
            return _tour_cache[2]
        parsed = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(parsed, dict) and isinstance(parsed.get("tours"), list):
            _tour_cache = (raw_path, mtime, parsed)
            return parsed
    except Exception:
        pass
    return _DEFAULT_TOUR_MANIFEST


def _format_tours_guide(role: Role) -> str:
    manifest = _load_tour_manifest()
    audience = _role_audience(role)
    lines: list[str] = ["### 站点新功能动态与交互式导览"]
    whats_new = manifest.get("whatsNew")
    if isinstance(whats_new, dict):
        wn_aud = whats_new.get("audience") or ["visitor", "user", "admin"]
        if audience in wn_aud:
            ver = str(whats_new.get("version") or "").strip()
            title = str(whats_new.get("title") or "").strip()
            summary = str(whats_new.get("summary") or "").strip()
            tid = str(whats_new.get("tourId") or "whats-new-latest").strip()
            lines.append(f"- **最新上新**（{ver}）：**{title}** — {summary}（导览 ID：`{tid}`）")

    tours = manifest.get("tours")
    if isinstance(tours, list):
        lines.append(
            "\n可用交互式聚光灯导览"
            "（对方同意体验后可调 `page_action(action='tour', target='<id>')` 启动）："
        )
        for item in tours:
            if not isinstance(item, dict):
                continue
            aud = item.get("audience") or ["visitor", "user", "admin"]
            if audience not in aud:
                continue
            tid = str(item.get("id") or "").strip()
            title = str(item.get("title") or tid).strip()
            summary = str(item.get("summary") or "").strip()
            if tid:
                lines.append(f"- `{tid}` · **{title}**：{summary}")
    return "\n".join(lines)


def _resolve_tour_target(target: str, *, role: Role) -> tuple[str | None, str]:
    manifest = _load_tour_manifest()
    audience = _role_audience(role)
    raw = target.strip().lower()
    wn = manifest.get("whatsNew")
    wn_tour_id = (
        str(wn.get("tourId") or "whats-new-latest")
        if isinstance(wn, dict)
        else "whats-new-latest"
    )

    aliases: dict[str, str] = {
        "": "auto",
        "auto": "auto",
        "onboarding": "auto",
        "guide": "auto",
        "导览": "auto",
        "新手": "auto",
        "新手导览": "auto",
        "visitor": "onboarding-visitor",
        "访客": "onboarding-visitor",
        "user": "onboarding-user",
        "用户": "onboarding-user",
        "admin": "onboarding-admin",
        "dashboard": "onboarding-admin",
        "后台": "onboarding-admin",
        "管理员": "onboarding-admin",
        "whats-new": wn_tour_id,
        "whats_new": wn_tour_id,
        "new": wn_tour_id,
        "latest": wn_tour_id,
        "新功能": wn_tour_id,
        "上新": wn_tour_id,
        "fishing": wn_tour_id,
    }
    resolved = aliases.get(raw, raw)
    if resolved == "auto":
        resolved = (
            "onboarding-admin"
            if audience == "admin"
            else "onboarding-user"
            if audience == "user"
            else "onboarding-visitor"
        )

    raw_tours = manifest.get("tours")
    tours: list[Any] = raw_tours if isinstance(raw_tours, list) else []
    for item in tours:
        if not isinstance(item, dict) or str(item.get("id") or "").strip().lower() != resolved:
            continue
        aud = item.get("audience") or ["visitor", "user", "admin"]
        if audience not in aud:
            return None, "forbidden"
        return str(item.get("id")), str(item.get("title") or resolved)
    return None, "not_found"


async def _run_browse_site(
    client: BlogV1Client,
    *,
    resource: Literal[
        "all", "about", "taxonomy", "announcements", "talks", "guestbook", "faq", "tours", "kb"
    ] = "all",
    query: str = "",
    limit: int = 8,
    role: Role = Role.VISITOR,
    config: RunnableConfig | None = None,
) -> str:
    if resource == "kb":
        return search_business_playbook(query, role=role)
    if resource == "tours":
        return _format_tours_guide(role)
    if resource == "faq":
        res = await client.get("/api/v1/public/support/topics", config=config)
        if not res.ok:
            return f"读取常见问题失败：{res.error_message}"
        rows = [r for r in res.data if isinstance(r, dict)] if isinstance(res.data, list) else []
        return _format_faq_topics(rows)
    include = None if resource == "all" else resource
    res = await client.get(
        "/api/v1/public/site-overview",
        params={"include": include, "limit": limit},
        config=config,
    )
    if not res.ok:
        return f"读取站点信息失败：{res.error_message}"
    return _format_site_overview(res.data if isinstance(res.data, dict) else {})


async def _verify_article_navigation(
    client: BlogV1Client,
    path: str,
    *,
    is_admin: bool,
    config: RunnableConfig | None,
) -> tuple[bool, str]:
    art_match = re.match(r"^/article/([1-9]\d*)(?:[?#].*)?$", path)
    if art_match:
        aid = int(art_match.group(1))
        # Frontend `/article/<id>` ALWAYS loads from public notes (even for admins);
        # private/draft articles 404 there and must be edited via `/dashboard/notes/newnote/<id>`.
        res = await client.get(f"/api/v1/public/articles/{aid}", config=config)
        if not res.ok and res.status in {400, 403, 404}:
            if is_admin:
                admin_res = await client.get(f"/api/v1/admin/articles/{aid}", config=config)
                if admin_res.ok and isinstance(admin_res.data, dict):
                    title = str(admin_res.data.get("title") or f"#{aid}").strip()
                    st = str(admin_res.data.get("status") or "private").strip()
                    return (
                        False,
                        f"文章 #{aid}（《{title}》）当前为非公开状态（{st}），"
                        f"前台 `/article/{aid}` 会显示 404，未执行跳转。"
                        f"如需编辑请跳转 `/dashboard/notes/newnote/{aid}`；"
                        "如需带用户阅读公开文章，请立即调用 `search_articles` "
                        "获取真实公开文章 ID 后再跳转。",
                    )
            return (
                False,
                f"文章 #{aid} 不存在或未公开发布，未执行跳转。"
                "请立即调用 `search_articles` 确认真实公开文章编号后再跳转。",
            )
        if res.ok and isinstance(res.data, dict):
            title = str(res.data.get("title") or "").strip()
            if title:
                return True, f"（《{title}》）"
        return True, ""

    cat_match = re.match(r"^/category/([1-9]\d*)(?:[?#].*)?$", path)
    if cat_match:
        cid = int(cat_match.group(1))
        res = await client.get(
            "/api/v1/public/site-overview",
            params={"include": "taxonomy"},
            config=config,
        )
        if res.ok and isinstance(res.data, dict):
            taxonomy = res.data.get("taxonomy")
            raw_cats = (
                taxonomy.get("categories")
                if isinstance(taxonomy, dict)
                else res.data.get("categories")
            )
            if isinstance(raw_cats, list):
                for cat in raw_cats:
                    if isinstance(cat, dict) and cat.get("id") == cid:
                        cname = str(cat.get("name") or "").strip()
                        return True, f"（分类「{cname}」）" if cname else ""
                return (
                    False,
                    f"分类 #{cid} 不存在，未执行跳转。"
                    "请先调用 `browse_site(resource='taxonomy')` 查真实分类编号。",
                )
    return True, ""


def _run_tour_action(
    target: str, *, role: Role, is_admin: bool
) -> tuple[str, dict[str, Any]]:
    effective_role = Role.ADMIN if is_admin and not role.is_admin else role
    tour_id, info = _resolve_tour_target(target, role=effective_role)
    if tour_id is None:
        if info == "forbidden":
            return f"当前角色无权启动该导览：{target}。", {}
        return (
            f"未找到导览 `{target}`，可先调 `browse_site(resource='tours')` 查看可用导览。",
            {},
        )
    return (
        f"已为你启动交互式聚光灯导览：{info}（{tour_id}）！",
        {"client_action": {"action": "tour", "tour_id": tour_id}},
    )


async def _run_navigate_action(
    client: BlogV1Client,
    *,
    target: str,
    is_admin: bool,
    iot_enabled: bool,
    config: RunnableConfig | None,
) -> tuple[str, dict[str, Any]]:
    path, status = _resolve_navigation_path(
        target, is_admin=is_admin, iot_enabled=iot_enabled
    )
    if path is None:
        available = _describe_available_routes(is_admin=is_admin, iot_enabled=iot_enabled)
        if status == "iot_disabled":
            return f"当前站点未开启物联网控制台（/device-console/）。可用页面：{available}", {}
        if status == "admin_forbidden":
            return f"当前角色无权访问管理后台路径：{target}。可用页面：{available}", {}
        return f"不支持或不存在的站内路径：{target}。请改用真实路径：{available}", {}
    ok, detail = await _verify_article_navigation(
        client, path, is_admin=is_admin, config=config
    )
    if not ok:
        return detail, {}
    return (
        f"已发送页面跳转指令：{path}{detail}",
        {"client_action": {"action": "navigate", "path": path}},
    )


async def _run_page_action(
    client: BlogV1Client,
    *,
    action: Literal["navigate", "theme", "effect", "scroll", "fishing", "tour"],
    target: str,
    role: Role = Role.VISITOR,
    is_admin: bool = False,
    iot_enabled: bool = True,
    config: RunnableConfig | None = None,
) -> tuple[str, dict[str, Any]]:
    if action == "navigate":
        return await _run_navigate_action(
            client, target=target, is_admin=is_admin, iot_enabled=iot_enabled, config=config
        )
    if action == "theme":
        mode = target.strip().lower()
        if mode not in {"dark", "light", "toggle"}:
            return "theme 仅支持 dark、light 或 toggle。", {}
        return (
            f"已切换主题模式：{mode}",
            {"client_action": {"action": "theme", "mode": mode}},
        )
    if action == "scroll":
        pos = target.strip().lower()
        if pos not in {"top", "bottom"}:
            return "scroll 仅支持 top 或 bottom。", {}
        return (
            f"已滚动页面至：{pos}",
            {"client_action": {"action": "scroll", "position": pos}},
        )
    if action == "fishing":
        return (
            "已为你打开泠月喵钓鱼小游戏界面！",
            {"client_action": {"action": "fishing", "op": "open"}},
        )
    if action == "tour":
        return _run_tour_action(target, role=role, is_admin=is_admin)
    effect = target.strip().lower()
    if effect not in {"sakura", "rain", "snow", "off"}:
        return "effect 仅支持 sakura、rain、snow 或 off。", {}
    return (
        f"已切换页面特效：{effect}",
        {"client_action": {"action": "effect", "effect": effect}},
    )


def build_public_tools(
    client: BlogV1Client,
    *,
    role: Role = Role.VISITOR,
    iot_enabled: bool | None = None,
    semantic_search: Callable[[str, int], list[dict[str, Any]]] | None = None,
    extension_catalog: str = "",
) -> list[BaseTool]:
    """Build the 4 core public/visitor tools with flat schemas and Markdown outputs."""
    is_admin = role.is_admin
    resolved_iot = settings.iot_enabled if iot_enabled is None else iot_enabled

    async def search_articles(
        config: RunnableConfig,
        query: str = "",
        category_id: int | None = None,
        tag: str = "",
        sort_by: Literal["latest", "views", "likes"] = "latest",
        limit: int = 5,
    ) -> str:
        return await _run_search_articles(
            client,
            semantic_search,
            query=query,
            category_id=category_id,
            tag=tag,
            sort_by=sort_by,
            limit=limit,
            config=config,
        )

    async def read_article(
        article_id: int,
        config: RunnableConfig,
        mode: Literal["auto", "outline", "full"] = "auto",
        section_title: str = "",
        char_offset: int = 0,
    ) -> str:
        return await _run_read_article(
            client,
            article_id=article_id,
            mode=mode,
            section_title=section_title,
            char_offset=char_offset,
            is_admin=is_admin,
            config=config,
        )

    async def browse_site(
        config: RunnableConfig,
        resource: Literal[
            "all", "about", "taxonomy", "announcements", "talks", "guestbook", "faq", "tours", "kb"
        ] = "all",
        query: str = "",
        limit: int = 8,
    ) -> str:
        return await _run_browse_site(
            client, resource=resource, query=query, limit=limit, role=role, config=config
        )

    async def page_action(
        action: Literal["navigate", "theme", "effect", "scroll", "fishing", "tour"],
        target: str,
        config: RunnableConfig,
    ) -> tuple[str, dict[str, Any]]:
        return await _run_page_action(
            client,
            action=action,
            target=target,
            role=role,
            is_admin=is_admin,
            iot_enabled=resolved_iot,
            config=config,
        )

    available_routes = _describe_available_routes(is_admin=is_admin, iot_enabled=resolved_iot)
    browse_desc = (
        "查站点介绍、分类标签、公告、说说、留言、faq、tours（新功能导览）"
        "或 kb（业务规则/SOP/微导览）。"
    )
    if extension_catalog.strip():
        browse_desc += (
            f"当前站内扩展服务目录：{extension_catalog.strip()}"
            "（涉及上述服务咨询或申请时，先调 resource='faq' 获取办理流程与要求）。"
        )

    return [
        StructuredTool.from_function(
            coroutine=search_articles,
            name="search_articles",
            description="搜索或浏览博客公开文章，一次返回标题、链接、分类、标签、浏览点赞数和摘要。",
            args_schema=SearchArticlesArgs,
        ),
        StructuredTool.from_function(
            coroutine=read_article,
            name="read_article",
            description=(
                "读指定文章（含草稿私密）正文/目录/章节；回答文章内容、细节或给看法评价前必调。"
                if is_admin
                else "读指定公开文章正文/目录/章节；回答文章内容、细节或给看法评价前必调。"
            ),
            args_schema=ReadArticleArgs,
        ),
        StructuredTool.from_function(
            coroutine=browse_site,
            name="browse_site",
            description=browse_desc,
            args_schema=BrowseSiteArgs,
        ),
        StructuredTool.from_function(
            coroutine=page_action,
            name="page_action",
            description=(
                "直接执行页面跳转、主题切换、滚动、特效、钓鱼小游戏或启动交互式聚光灯导览（tour）。"
                f"当前可用站内跳转路径：{available_routes}。"
            ),
            args_schema=PageActionArgs,
            response_format="content_and_artifact",
        ),
    ]
