"""Offline unit tests for the S4 incremental RAG Outbox worker and OpenAI-compatible embedder."""

from __future__ import annotations

import json
from contextlib import asynccontextmanager
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest

from agent.v2.client import BlogV1Client
from agent.v2.rag.indexer import SyncSummary
from agent.v2.rag.worker import (
    _RETRY_EMBED_CHARS,
    IncrementalRagWorker,
    _article_version_ms,
    embed_texts_openai_compatible,
)


class _FakeCursor:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self._rows = rows

    async def fetchall(self) -> list[dict[str, Any]]:
        return list(self._rows)


class _FakeConn:
    def __init__(self, indexed_ids: list[int]) -> None:
        self._indexed_ids = indexed_ids

    async def execute(self, sql: str, params: Any = None) -> _FakeCursor:
        _ = (sql, params)
        return _FakeCursor([{"article_id": aid} for aid in self._indexed_ids])


class _FakePool:
    def __init__(self, indexed_ids: list[int]) -> None:
        self._indexed_ids = indexed_ids

    @asynccontextmanager
    async def connection(self) -> Any:
        yield _FakeConn(self._indexed_ids)


@pytest.mark.anyio
async def test_embed_texts_batches_sorts_and_retries_on_500() -> None:
    calls: list[dict[str, Any]] = []
    retried = False

    def _handler(req: httpx.Request) -> httpx.Response:
        nonlocal retried
        body = json.loads(req.content.decode("utf-8"))
        calls.append({"url": str(req.url), "auth": req.headers.get("authorization"), "body": body})
        # Simulate first batch hitting HTTP 500 on long text; retry truncates and succeeds.
        if not retried and len(body["input"][0]) > _RETRY_EMBED_CHARS:
            retried = True
            return httpx.Response(500, json={"error": "context length overflow"})
        # Return embeddings out of order to verify index-based re-ordering.
        data = [
            {"index": i, "embedding": [float(i + 1), 0.5]}
            for i in reversed(range(len(body["input"])))
        ]
        return httpx.Response(200, json={"data": data})

    transport = httpx.MockTransport(_handler)
    vectors = await embed_texts_openai_compatible(
        ["长文本" * 200, "第二段"],
        base_url="http://embed.local/v1",
        api_key="test-embed-key",
        model="bge-small-zh-v1.5",
        transport=transport,
    )
    assert retried is True
    assert len(calls) == 2
    assert calls[0]["url"] == "http://embed.local/v1/embeddings"
    assert calls[0]["auth"] == "Bearer test-embed-key"
    assert len(calls[1]["body"]["input"][0]) <= _RETRY_EMBED_CHARS
    assert vectors == [[1.0, 0.5], [2.0, 0.5]]


@pytest.mark.anyio
async def test_embed_texts_returns_empty_when_unconfigured() -> None:
    assert await embed_texts_openai_compatible([], base_url="http://x", model="m") == []
    assert await embed_texts_openai_compatible(["hi"], base_url="", model="m") == []
    assert await embed_texts_openai_compatible(["hi"], base_url="http://x", model="") == []


def test_article_version_ms_parses_iso_and_falls_back() -> None:
    ms_z = _article_version_ms({"updated_at": "2026-12-29T10:00:00Z"})
    ms_camel = _article_version_ms({"updatedAt": "2026-12-29T10:00:00"})
    assert ms_z == ms_camel
    assert ms_z > 1_700_000_000_000
    assert _article_version_ms({"updated_at": "not-a-timestamp"}) > 0


@pytest.mark.anyio
async def test_worker_backfill_paginates_skips_indexed_and_isolates_errors() -> None:
    def _handler(req: httpx.Request) -> httpx.Response:
        page = int(req.url.params.get("page", "1"))
        if page == 1:
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "data": [
                        {"id": 101, "updated_at": "2026-12-01T00:00:00Z"},  # already indexed
                        {"id": 102, "updated_at": "2026-12-02T00:00:00Z"},  # will fail
                    ],
                },
            )
        if page == 2:
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "data": [
                        {"id": 103, "updated_at": "2026-12-03T00:00:00Z"},  # succeeds
                    ],
                },
            )
        return httpx.Response(200, json={"ok": True, "data": []})

    client = BlogV1Client(base_url="http://mock.local", transport=httpx.MockTransport(_handler))
    worker = IncrementalRagWorker(_FakePool([101]), blog_client=client, use_embeddings=False)
    worker._store.setup = AsyncMock()  # type: ignore[method-assign]
    worker._cursor_store.setup = AsyncMock()  # type: ignore[method-assign]

    reindexed: list[int] = []

    async def _fake_reindex(aid: int, *, version: int) -> str:
        _ = version
        reindexed.append(aid)
        if aid == 102:
            raise RuntimeError("transient host error")
        return "upserted"

    worker._indexer.reindex_article = _fake_reindex  # type: ignore[method-assign]
    worker._indexer.sync_once = AsyncMock(  # type: ignore[method-assign]
        return_value=SyncSummary(processed=2, upserted=1, deleted=1, skipped_stale=0, last_seq=9)
    )

    await worker.setup()
    count = await worker.backfill_if_empty(limit=2, max_pages=5)
    summary = await worker.sync_once()
    await worker.aclose()

    assert reindexed == [102, 103], "article 101 must be skipped; 102 error must not block 103"
    assert count == 1
    assert summary.upserted == 1
    assert summary.deleted == 1
