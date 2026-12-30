"""Unit tests for RAG synergy, card hydration, taxonomy level, and unified admin search."""

from __future__ import annotations

import asyncio
from typing import Any

import httpx
import pytest

from agent.v2.client import BlogV1Client
from agent.v2.rag.chunking import chunk_article
from agent.v2.rag.indexer import IncrementalRagIndexer, SyncSummary
from agent.v2.rag.worker import IncrementalRagWorker
from agent.v2.tools.admin_ops import _run_admin_taxonomy
from agent.v2.tools.admin_read import _run_admin_list
from agent.v2.tools.public import _run_search_articles


def test_indexer_extracts_category_dict_name_cleanly() -> None:
    cat = IncrementalRagIndexer._extract_category({"category": {"id": 7, "name": "后端工程"}})
    assert cat == "后端工程"
    assert IncrementalRagIndexer._extract_category({"category_name": "前端"}) == "前端"
    chunks = chunk_article(
        article_id=10,
        title="Rust 异步调度",
        content="## 连接池\n使用 Tokio 与 SQLx。",
        category="后端工程",
        tags=["Rust"],
    )
    assert chunks
    assert "后端" in chunks[0].title_tokens
    assert "工程" in chunks[0].title_tokens
    assert "连接池" in chunks[0].title_tokens
    assert "rust" in chunks[0].title_tokens
    assert "id" not in chunks[0].title_tokens.split()


@pytest.mark.anyio
async def test_search_articles_hydrates_semantic_cards_and_respects_scoped_filter() -> None:
    seen_urls: list[str] = []

    def _handler(req: httpx.Request) -> httpx.Response:
        seen_urls.append(str(req.url))
        if req.url.params.get("ids") == "99":
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "data": [
                        {
                            "id": 99,
                            "title": "深度解析 PG 索引",
                            "summary": "GIN 与 B-tree 实战",
                            "url": "/article/99",
                            "category": {"id": 2, "name": "数据库"},
                            "tags": ["PostgreSQL"],
                            "stats": {"views": 88, "likes": 12, "comments": 3},
                        }
                    ],
                },
            )
        return httpx.Response(200, json={"ok": True, "data": [], "meta": {"total": 0}})

    async def _fake_semantic(q: str, limit: int) -> list[dict[str, Any]]:
        _ = (q, limit)
        return [{"id": 99, "title": "深度解析 PG 索引", "snippet": "pg_trgm 加速 ILIKE"}]

    client = BlogV1Client(base_url="http://mock.local", transport=httpx.MockTransport(_handler))
    try:
        unscoped = await _run_search_articles(client, _fake_semantic, query="索引优化", limit=5)
        assert "数据库" in unscoped
        assert "PostgreSQL" in unscoped
        assert "混合检索命中" not in unscoped
        assert any("ids=99" in u for u in seen_urls)

        # Scoped category/tag filter must NOT append unfiltered semantic hits from other categories.
        scoped = await _run_search_articles(
            client, _fake_semantic, query="索引优化", category_id=5, limit=5
        )
        assert "未找到匹配的文章" in scoped
    finally:
        await client.aclose()


@pytest.mark.anyio
async def test_admin_list_all_calls_unified_admin_search() -> None:
    def _handler(req: httpx.Request) -> httpx.Response:
        assert req.url.path == "/api/v1/admin/search"
        assert req.url.params.get("q") == "rust"
        return httpx.Response(
            200,
            json={
                "ok": True,
                "data": {
                    "query": "rust",
                    "total": 2,
                    "groups": [
                        {
                            "kind": "articles",
                            "label": "文章与草稿",
                            "items": [
                                {
                                    "id": 12,
                                    "title": "Rust 优化指南",
                                    "snippet": "零复制解析",
                                    "status": "public",
                                    "route": "/dashboard/notes/newnote/12",
                                }
                            ],
                        },
                        {
                            "kind": "todos",
                            "label": "后台待办",
                            "items": [
                                {
                                    "id": 3,
                                    "title": "升级 Rust 依赖",
                                    "snippet": "控制台待办",
                                    "status": "open",
                                    "route": "/dashboard",
                                }
                            ],
                        },
                    ],
                },
            },
        )

    client = BlogV1Client(base_url="http://mock.local", transport=httpx.MockTransport(_handler))
    try:
        text = await _run_admin_list(client, resource="all", query="rust", limit=6)
        assert "后台全局搜索「rust」（共命中 2 条）" in text
        assert "Rust 优化指南" in text
        assert "/dashboard/notes/newnote/12" in text
        assert "升级 Rust 依赖" in text
    finally:
        await client.aclose()


@pytest.mark.anyio
async def test_admin_taxonomy_passes_level_two_on_tag_update() -> None:
    captured: dict[str, Any] = {}

    def _handler(req: httpx.Request) -> httpx.Response:
        captured["method"] = req.method
        captured["path"] = req.url.path
        captured["body"] = req.read().decode("utf-8")
        return httpx.Response(200, json={"ok": True, "data": {"id": 5, "name": "Tokio"}})

    client = BlogV1Client(base_url="http://mock.local", transport=httpx.MockTransport(_handler))
    try:
        out = await _run_admin_taxonomy(
            client,
            resource="tag",
            action="update",
            target_id=5,
            name="Tokio",
            level="two",
            color="#3B82F6",
        )
        assert "已更新 tag #5" in out
        assert captured["method"] == "PATCH"
        assert captured["path"] == "/api/v1/admin/taxonomy/tag/5"
        assert '"level": "two"' in captured["body"] or '"level":"two"' in captured["body"]
    finally:
        await client.aclose()


@pytest.mark.anyio
async def test_worker_sync_once_coalesces_overlapping_calls() -> None:
    class _StubPool:
        pass

    client = BlogV1Client(
        base_url="http://mock.local",
        transport=httpx.MockTransport(lambda _req: httpx.Response(200, json={"ok": True})),
    )
    worker = IncrementalRagWorker(_StubPool(), blog_client=client, use_embeddings=False)
    calls = 0
    started = asyncio.Event()
    release = asyncio.Event()

    async def _slow_sync(*, limit: int = 50) -> SyncSummary:
        nonlocal calls
        _ = limit
        calls += 1
        if calls == 1:
            started.set()
            await release.wait()
        return SyncSummary(processed=1, upserted=1, deleted=0, skipped_stale=0, last_seq=calls)

    worker._indexer.sync_once = _slow_sync  # type: ignore[method-assign]
    try:
        t1 = asyncio.create_task(worker.sync_once())
        await started.wait()
        # Two overlapping triggers while locked should coalesce into a single follow-up pass.
        r2 = await worker.sync_once()
        r3 = await worker.sync_once()
        assert r2.processed == 0 and r3.processed == 0
        release.set()
        r1 = await t1
        assert calls == 2
        assert r1.processed == 2
        assert r1.last_seq == 2
    finally:
        await worker.aclose()
