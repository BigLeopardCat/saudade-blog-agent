"""Tests for ADR-0041 S4 (incremental article_chunk RAG) and S5 (OTel GenAI / Langfuse)."""

from __future__ import annotations

import base64
import json
from collections.abc import Sequence

import httpx
import pytest

from agent.v2.client import BlogV1Client
from agent.v2.events import DomainEvent, DomainEventClient, InMemoryCursorStore
from agent.v2.observability import build_otlp_payload, export_turn_otlp, resolve_otlp_config
from agent.v2.rag import IncrementalRagIndexer, InMemoryChunkStore, chunk_article


def test_s4_chunk_article_tracks_headings_and_ignores_code_fences() -> None:
    md = (
        "# 架构总览\n"
        "介绍 Rust 异步与 LangGraph。\n"
        "```python\n"
        "# 这是代码注释不是标题\n"
        "print('hello')\n"
        "```\n"
        "## 性能优化\n"
        "使用 pgvector 和 GIN 索引加速混合检索。\n"
    )
    chunks = chunk_article(
        article_id=42,
        title="Saudade 架构指南",
        content=md,
        tags=["Rust", "RAG"],
        category="工程",
        version=10,
    )
    assert len(chunks) == 2
    assert chunks[0].heading_path == ("架构总览",)
    assert "# 这是代码注释不是标题" in chunks[0].content
    assert chunks[1].heading_path == ("架构总览", "性能优化")
    assert "pgvector" in chunks[1].lexical_tokens


@pytest.mark.anyio
async def test_s4_incremental_indexer_handles_upsert_stale_and_delete() -> None:
    fetched_articles: list[int] = []
    articles_db = {
        42: {
            "id": 42,
            "title": "深入理解 Rust 异步",
            "content": "# 原理\nTokio 任务调度与 Future 状态机。",
            "tags": ["Rust"],
            "category_name": "后端",
        },
        99: {
            "id": 99,
            "title": "猫娘前端特效",
            "content": "# Live2D\n看板娘动画与 WebGL 渲染。",
            "tags": ["前端"],
            "category_name": "前端",
        },
    }

    def _blog_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v1/internal/events":
            after = int(request.url.params.get("after_seq", "0"))
            if after == 0:
                return httpx.Response(
                    200,
                    json={
                        "data": {
                            "items": [
                                {
                                    "seq": 1,
                                    "event_type": "article.upserted",
                                    "entity_type": "article",
                                    "entity_id": 42,
                                    "version": 100,
                                },
                                {
                                    "seq": 2,
                                    "event_type": "article.upserted",
                                    "entity_type": "article",
                                    "entity_id": 99,
                                    "version": 100,
                                },
                            ],
                            "next_after_seq": 2,
                            "has_more": False,
                        }
                    },
                )
            return httpx.Response(
                200, json={"data": {"items": [], "next_after_seq": after, "has_more": False}}
            )
        if request.url.path.startswith("/api/v1/public/articles/"):
            aid = int(request.url.path.rsplit("/", 1)[-1])
            fetched_articles.append(aid)
            if aid in articles_db:
                return httpx.Response(200, json={"ok": True, "data": articles_db[aid]})
            return httpx.Response(404, json={"ok": False, "error": {"message": "not found"}})
        return httpx.Response(404)

    async def _fake_embed(texts: Sequence[str]) -> list[list[float]]:
        out: list[list[float]] = []
        for txt in texts:
            if "Rust" in txt or "Tokio" in txt:
                out.append([1.0, 0.0])
            else:
                out.append([0.0, 1.0])
        return out

    transport = httpx.MockTransport(_blog_handler)
    blog_client = BlogV1Client(base_url="http://mock.local", transport=transport)
    cursor_store = InMemoryCursorStore()
    event_client = DomainEventClient(
        consumer_name="rag",
        cursor_store=cursor_store,
        base_url="http://mock.local",
        token="secret",
        transport=transport,
    )
    chunk_store = InMemoryChunkStore()
    indexer = IncrementalRagIndexer(
        store=chunk_store,
        blog_client=blog_client,
        event_client=event_client,
        embed_fn=_fake_embed,
    )

    summary = await indexer.sync_once()
    assert summary.upserted == 2 and summary.last_seq == 2
    assert await cursor_store.get_cursor("rag") == 2
    assert fetched_articles == [42, 99]

    hits = await chunk_store.hybrid_search("Tokio 调度", query_vector=[0.95, 0.05], top_k=2)
    assert hits and hits[0].article_id == 42

    # Out-of-order stale version must NOT overwrite newer content.
    articles_db[42]["title"] = "旧标题"
    stale = await indexer.apply_event(
        DomainEvent(
            seq=3,
            event_type="article.upserted",
            entity_type="article",
            entity_id=42,
            version=50,
        )
    )
    assert stale == "skipped_stale"
    hits_after_stale = await chunk_store.hybrid_search("Tokio", query_vector=[1.0, 0.0], top_k=1)
    assert hits_after_stale[0].title == "深入理解 Rust 异步"

    # Deleting article #42 removes ONLY #42 while leaving #99 intact.
    deleted = await indexer.apply_event(
        DomainEvent(
            seq=4,
            event_type="article.deleted",
            entity_type="article",
            entity_id=42,
            version=150,
        )
    )
    assert deleted == "deleted"
    remaining = await chunk_store.hybrid_search("Live2D", query_vector=[0.0, 1.0], top_k=5)
    assert [h.article_id for h in remaining] == [99]
    await blog_client.aclose()


@pytest.mark.anyio
async def test_s5_otlp_langfuse_config_payload_and_export() -> None:
    assert resolve_otlp_config({}) is None

    lf_cfg = resolve_otlp_config(
        {
            "LANGFUSE_PUBLIC_KEY": "pk-lf-123",
            "LANGFUSE_SECRET_KEY": "sk-lf-456",
            "LANGFUSE_HOST": "http://127.0.0.1:3001/",
        }
    )
    assert lf_cfg is not None
    assert lf_cfg.endpoint == "http://127.0.0.1:3001/api/public/otel/v1/traces"
    expected_b64 = base64.b64encode(b"pk-lf-123:sk-lf-456").decode("ascii")
    assert lf_cfg.headers["Authorization"] == f"Basic {expected_b64}"

    record = {
        "trace_id": "abcdef0123456789",
        "thread_id": "u1:c42",
        "role": "admin",
        "kind": "chat",
        "status": "ok",
        "model": "deepseek-v4.1-flash",
        "sha": "d3237fc2",
        "duration_ms": 1800,
        "ttft_ms": 620,
        "rounds": 2,
        "input_tokens": 3200,
        "output_tokens": 180,
        "cache_read_tokens": 2800,
        "tool_calls": [
            {
                "call_id": "c1",
                "name": "search_articles",
                "status": "success",
                "started_ms": 200,
                "ended_ms": 550,
                "duration_ms": 350,
            },
            {
                "call_id": "c2",
                "name": "admin_delete_records",
                "status": "rejected",
                "started_ms": 900,
                "ended_ms": 950,
                "duration_ms": 50,
            },
        ],
    }
    payload = build_otlp_payload(record)
    spans = payload["resourceSpans"][0]["scopeSpans"][0]["spans"]
    names = [s["name"] for s in spans]
    assert names == [
        "agent.run",
        "gen_ai.chat",
        "gen_ai.execute_tool:search_articles",
        "gen_ai.execute_tool:admin_delete_records",
    ]
    root_id = spans[0]["spanId"]
    assert all(s["parentSpanId"] == root_id for s in spans[1:])
    assert spans[3]["status"]["code"] == 2  # rejected tool recorded as error status
    # Tool spans carry real per-tool timing, not the root span's full window.
    root_start = int(spans[0]["startTimeUnixNano"])
    assert int(spans[2]["startTimeUnixNano"]) == root_start + 200_000_000
    assert int(spans[2]["endTimeUnixNano"]) == root_start + 550_000_000
    assert int(spans[3]["startTimeUnixNano"]) == root_start + 900_000_000
    assert int(spans[3]["endTimeUnixNano"]) == root_start + 950_000_000

    posted: list[tuple[str, str, dict[str, object]]] = []

    def _otlp_handler(request: httpx.Request) -> httpx.Response:
        posted.append(
            (
                str(request.url),
                request.headers.get("Authorization", ""),
                json.loads(request.content.decode("utf-8")),
            )
        )
        return httpx.Response(200, json={"partialSuccess": {}})

    ok = await export_turn_otlp(
        record,
        config=lf_cfg,
        transport=httpx.MockTransport(_otlp_handler),
    )
    assert ok is True
    assert len(posted) == 1
    assert posted[0][0] == "http://127.0.0.1:3001/api/public/otel/v1/traces"
    assert posted[0][1] == f"Basic {expected_b64}"


def test_rag_backfill_version_ms_parses_updated_at() -> None:
    from agent.v2.rag.worker import _article_version_ms

    ts_ms = _article_version_ms({"updated_at": "2026-12-24T12:00:00Z"})
    assert ts_ms == 1798113600000
    assert _article_version_ms({"updatedAt": "2026-12-24 12:00:00"}) == 1798113600000
    assert _article_version_ms({}) > 1_700_000_000_000


@pytest.mark.anyio
async def test_postgres_chunk_store_upsert_uses_transaction() -> None:
    from contextlib import asynccontextmanager
    from typing import Any

    from agent.v2.rag.store import PostgresChunkStore

    events: list[str] = []

    class _FakeCursor:
        async def fetchone(self) -> dict[str, int]:
            return {"v": 0}

    class _FakeConn:
        @asynccontextmanager
        async def transaction(self) -> Any:
            events.append("tx_enter")
            try:
                yield self
            finally:
                events.append("tx_exit")

        async def execute(self, sql: str, _params: Any = None) -> _FakeCursor:
            events.append(sql.strip().split()[0].upper())
            return _FakeCursor()

    class _FakePool:
        @asynccontextmanager
        async def connection(self) -> Any:
            yield _FakeConn()

    store = PostgresChunkStore(_FakePool())
    chunks = chunk_article(
        article_id=7,
        title="Test",
        content="# Intro\nHello world",
        tags=["rust"],
        category="tech",
        version=1798113600000,
    )
    applied = await store.upsert_article(7, chunks, version=1798113600000)
    assert applied is True
    assert events[0] == "tx_enter"
    assert events[-1] == "tx_exit"
    assert "DELETE" in events
    assert "INSERT" in events
