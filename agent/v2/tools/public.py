"""Public visitor tools returning clean, LLM-friendly Markdown (Tier 0)."""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import Any, Literal

from langchain_core.runnables import RunnableConfig
from langchain_core.tools import BaseTool, StructuredTool
from pydantic import BaseModel, Field

from agent.v2.client import BlogV1Client

# Short articles fit directly into one tool result; longer ones default to outline + section reads.
AUTO_FULL_TEXT_CHARS = 6000
MAX_SECTION_CHARS = 8000

_VALID_ROUTES: dict[str, str] = {
    "home": "/",
    "articles": "/articles",
    "archive": "/archive",
    "categories": "/categories",
    "tags": "/tags",
    "talks": "/talks",
    "guestbook": "/board",
    "about": "/about",
    "graph": "/graph",
}


class SearchArticlesArgs(BaseModel):
    query: str = Field(default="", description="搜索关键词或主题，留空表示浏览文章列表。")
    category_id: int | None = Field(default=None, description="可选分类 ID。")
    tag: str = Field(default="", description="可选标签名过滤。")
    sort_by: Literal["latest", "views", "likes"] = Field(
        default="latest",
        description="排序方式：latest（最新）、views（浏览量最高）、likes（点赞最多）。",
    )
    limit: int = Field(default=5, ge=1, le=20, description="返回条数，默认 5。")


class ReadArticleArgs(BaseModel):
    article_id: int = Field(..., gt=0, description="公开文章编号。")
    mode: Literal["auto", "outline", "full"] = Field(
        default="auto",
        description="auto（短文直接给全文，长文给目录大纲）、outline（仅目录）、full（完整或截断正文）。",
    )
    section_title: str = Field(
        default="",
        description="按标题读取长文的特定章节（填写目录中的章节标题或关键词）。",
    )


class BrowseSiteArgs(BaseModel):
    resource: Literal["all", "about", "taxonomy", "announcements", "talks", "guestbook"] = Field(
        default="all",
        description="查看站点信息类型：all、about、taxonomy（分类与标签）、announcements、talks、guestbook。",
    )
    limit: int = Field(default=8, ge=1, le=20, description="每种动态返回的条数。")


class PageActionArgs(BaseModel):
    action: Literal["navigate", "theme", "effect", "scroll"] = Field(
        ...,
        description=(
            "前端页面动作：navigate（跳转页面）、theme（切换明暗主题）、"
            "effect（背景特效）、scroll（滚动到顶部/底部）。"
        ),
    )
    target: str = Field(
        ...,
        description=(
            "动作目标：navigate 传路径如 /about、/article/42 或 home/archive/guestbook；"
            "theme 传 dark/light/toggle；effect 传 sakura/rain/snow/off；"
            "scroll 传 top/bottom。"
        ),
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


def extract_section(markdown: str, section_title: str) -> str | None:
    """Extract a Markdown heading subtree matching `section_title` (case-insensitive substring)."""
    needle = section_title.strip().lower()
    if not needle:
        return None
    lines = markdown.splitlines()
    start_idx: int | None = None
    start_level = 7
    in_fence = False

    for idx, line in enumerate(lines):
        stripped = line.strip()
        if stripped.startswith("```"):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        match = re.match(r"^(#{1,6})\s+(.+?)\s*$", stripped)
        if not match:
            continue
        level = len(match.group(1))
        heading = match.group(2).strip()
        if start_idx is None:
            if needle in heading.lower():
                start_idx = idx
                start_level = level
        elif level <= start_level:
            return "\n".join(lines[start_idx:idx]).strip()

    if start_idx is not None:
        return "\n".join(lines[start_idx:]).strip()
    return None


def _format_outline(headings: list[dict[str, Any]]) -> str:
    if not headings:
        return "（本文未划分二级标题）"
    return "\n".join(
        f"{'  ' * max(0, int(h.get('level', 1)) - 1)}- {h.get('title', '')}"
        for h in headings[:40]
    )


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
        cat_text = "、".join(f"{c.get('name')}(#{c.get('id')})" for c in cats) or "无"
        tag_groups = taxonomy.get("tags") or []
        tag_lines = []
        for g in tag_groups:
            children = "、".join(str(c.get("name")) for c in (g.get("children") or []))
            tag_lines.append(f"- {g.get('name')}: {children}" if children else f"- {g.get('name')}")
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


def _resolve_navigation_path(target: str) -> str | None:
    cleaned = target.strip()
    if cleaned.lower() in _VALID_ROUTES:
        return _VALID_ROUTES[cleaned.lower()]
    if cleaned.startswith("/") and not cleaned.startswith("//") and ".." not in cleaned:
        return cleaned
    return None


async def _run_search_articles(
    client: BlogV1Client,
    semantic_search: Callable[[str, int], list[dict[str, Any]]] | None,
    *,
    query: str = "",
    category_id: int | None = None,
    tag: str = "",
    sort_by: Literal["latest", "views", "likes"] = "latest",
    limit: int = 5,
    config: RunnableConfig | None = None,
) -> str:
    res = await client.get(
        "/api/v1/public/articles",
        params={
            "q": query.strip() or None,
            "category_id": category_id,
            "tag": tag.strip() or None,
            "sort": sort_by,
            "page": 1,
            "page_size": limit,
        },
        config=config,
    )
    if not res.ok:
        return f"查询文章失败：{res.error_message}"

    items: list[dict[str, Any]] = res.data if isinstance(res.data, list) else []
    total = (res.meta or {}).get("total", len(items))
    lines = [format_article_card(card) for card in items]

    if query.strip() and semantic_search is not None and len(items) < limit:
        seen_ids = {int(c["id"]) for c in items if isinstance(c.get("id"), int)}
        for hit in semantic_search(query.strip(), limit):
            hid = hit.get("id")
            if isinstance(hid, int) and hid not in seen_ids:
                seen_ids.add(hid)
                title = hit.get("title") or f"文章 #{hid}"
                snippet = str(hit.get("snippet") or "").strip()[:200]
                lines.append(
                    f"- [#{hid} {title}](/article/{hid})（语义检索相关）\n  片段：{snippet}"
                )

    if not lines:
        return f"未找到匹配的文章（检索条件：query={query!r}, tag={tag!r}）。"
    return f"共找到 {total} 篇相关公开文章（展示前 {len(lines)} 篇）：\n" + "\n".join(lines)


async def _run_read_article(
    client: BlogV1Client,
    *,
    article_id: int,
    mode: Literal["auto", "outline", "full"] = "auto",
    section_title: str = "",
    config: RunnableConfig | None = None,
) -> str:
    res = await client.get(f"/api/v1/public/articles/{article_id}", config=config)
    if not res.ok:
        return f"读取文章 #{article_id} 失败：{res.error_message}"

    data = res.data if isinstance(res.data, dict) else {}
    header = format_article_card(data)
    content = str(data.get("content") or "")
    raw_headings = data.get("headings")
    headings: list[dict[str, Any]] = (
        [h for h in raw_headings if isinstance(h, dict)]
        if isinstance(raw_headings, list)
        else []
    )

    if section_title.strip():
        extracted = extract_section(content, section_title)
        if extracted:
            clipped = extracted[:MAX_SECTION_CHARS]
            suffix = "\n\n（章节内容较长已截断）" if len(extracted) > MAX_SECTION_CHARS else ""
            return f"{header}\n\n---\n{clipped}{suffix}"
        return (
            f"{header}\n\n未找到匹配「{section_title}」的章节。本文目录如下：\n"
            + _format_outline(headings)
        )

    if mode == "outline" or (mode == "auto" and len(content) > AUTO_FULL_TEXT_CHARS):
        intro = content[:1200].strip()
        return (
            f"{header}\n\n文章全文共 {len(content)} 字，已为你返回目录与开头概览。"
            f"如需精读某一部分，请再次调用 `read_article` 并传入 `section_title`：\n\n"
            f"### 目录\n{_format_outline(headings)}\n\n### 开头摘录\n{intro}"
        )

    clipped = content[:MAX_SECTION_CHARS]
    suffix = (
        "\n\n（全文较长已截断，可传 section_title 读取后续章节）"
        if len(content) > MAX_SECTION_CHARS
        else ""
    )
    return f"{header}\n\n---\n{clipped}{suffix}"


async def _run_browse_site(
    client: BlogV1Client,
    *,
    resource: Literal["all", "about", "taxonomy", "announcements", "talks", "guestbook"] = "all",
    limit: int = 8,
    config: RunnableConfig | None = None,
) -> str:
    include = None if resource == "all" else resource
    res = await client.get(
        "/api/v1/public/site-overview",
        params={"include": include, "limit": limit},
        config=config,
    )
    if not res.ok:
        return f"读取站点信息失败：{res.error_message}"
    return _format_site_overview(res.data if isinstance(res.data, dict) else {})


async def _run_page_action(
    *,
    action: Literal["navigate", "theme", "effect", "scroll"],
    target: str,
) -> tuple[str, dict[str, Any]]:
    if action == "navigate":
        path = _resolve_navigation_path(target)
        if path is None:
            return f"不支持的站内路径：{target}", {}
        return (
            f"已发送页面跳转指令：{path}",
            {"client_action": {"action": "navigate", "path": path}},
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
    semantic_search: Callable[[str, int], list[dict[str, Any]]] | None = None,
) -> list[BaseTool]:
    """Build the 4 core public/visitor tools with flat schemas and Markdown outputs."""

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
    ) -> str:
        return await _run_read_article(
            client,
            article_id=article_id,
            mode=mode,
            section_title=section_title,
            config=config,
        )

    async def browse_site(
        config: RunnableConfig,
        resource: Literal[
            "all", "about", "taxonomy", "announcements", "talks", "guestbook"
        ] = "all",
        limit: int = 8,
    ) -> str:
        return await _run_browse_site(client, resource=resource, limit=limit, config=config)

    async def page_action(
        action: Literal["navigate", "theme", "effect", "scroll"],
        target: str,
    ) -> tuple[str, dict[str, Any]]:
        return await _run_page_action(action=action, target=target)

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
            description="阅读指定公开文章的正文、目录大纲或按章节标题精读。",
            args_schema=ReadArticleArgs,
        ),
        StructuredTool.from_function(
            coroutine=browse_site,
            name="browse_site",
            description="查看博客介绍、作者社交链接、分类标签目录、最新公告、说说或河灯留言。",
            args_schema=BrowseSiteArgs,
        ),
        StructuredTool.from_function(
            coroutine=page_action,
            name="page_action",
            description=(
                "直接执行浏览器页面跳转、明暗主题切换、滚动到顶部/底部或樱花/雨雪特效，无需用户确认。"
            ),
            args_schema=PageActionArgs,
            response_format="content_and_artifact",
        ),
    ]
