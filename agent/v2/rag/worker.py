"""Background S4 incremental RAG worker consuming Rust `domain_event` outbox."""

from __future__ import annotations

import logging
from collections.abc import Sequence
from typing import Any

import httpx

from agent.v2.client import BlogV1Client
from agent.v2.events import DomainEventClient, PostgresCursorStore
from agent.v2.rag.indexer import IncrementalRagIndexer, SyncSummary
from agent.v2.rag.store import PostgresChunkStore
from config.settings import settings

logger = logging.getLogger(__name__)


async def embed_texts_openai_compatible(
    texts: Sequence[str],
    *,
    base_url: str | None = None,
    api_key: str | None = None,
    model: str | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> list[list[float]]:
    """Call local or remote OpenAI-compatible `/v1/embeddings` endpoint."""
    raw_base = base_url if base_url is not None else settings.embedding_base_url
    url_base = raw_base.strip().rstrip("/")
    mdl = (model if model is not None else settings.embedding_model).strip()
    key = (api_key if api_key is not None else settings.embedding_api_key).strip()
    if not url_base or not mdl or not texts:
        return []
    endpoint = url_base if url_base.endswith("/embeddings") else f"{url_base}/embeddings"
    headers = {"Content-Type": "application/json"}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    async with httpx.AsyncClient(
        timeout=httpx.Timeout(float(settings.embedding_timeout)),
        transport=transport,
        trust_env=False,
    ) as client:
        resp = await client.post(
            endpoint,
            json={"model": mdl, "input": list(texts)},
            headers=headers,
        )
        resp.raise_for_status()
        payload = resp.json()
    rows = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(rows, list):
        return []
    ordered = sorted(
        (r for r in rows if isinstance(r, dict)),
        key=lambda r: int(r.get("index", 0)),
    )
    return [
        [float(x) for x in r["embedding"]]
        for r in ordered
        if isinstance(r.get("embedding"), list)
    ]


class IncrementalRagWorker:
    """Manages PostgreSQL `article_chunk` schema, initial backfill, and periodic outbox sync."""

    def __init__(
        self,
        pool: Any,
        *,
        blog_client: BlogV1Client | None = None,
        use_embeddings: bool = True,
    ) -> None:
        self._pool = pool
        self._client = blog_client or BlogV1Client(timeout=15.0)
        self._owns_client = blog_client is None
        self._store = PostgresChunkStore(pool)
        self._cursor_store = PostgresCursorStore(pool)
        self._events = DomainEventClient(
            consumer_name="rag_indexer",
            cursor_store=self._cursor_store,
        )
        has_embed_cfg = bool(
            settings.embedding_base_url.strip() and settings.embedding_model.strip()
        )
        embed_fn = embed_texts_openai_compatible if (use_embeddings and has_embed_cfg) else None
        self._indexer = IncrementalRagIndexer(
            store=self._store,
            blog_client=self._client,
            event_client=self._events,
            embed_fn=embed_fn,
        )

    async def setup(self) -> None:
        await self._store.setup()
        await self._cursor_store.setup()

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    async def _chunk_count(self) -> int:
        async with self._pool.connection() as conn:
            cur = await conn.execute("SELECT COUNT(*) AS cnt FROM article_chunk")
            row = await cur.fetchone()
        return int(row["cnt"]) if row else 0

    async def backfill_if_empty(self, *, limit: int = 50) -> int:
        """Populate `article_chunk` from public articles when cold-starting."""
        if await self._chunk_count() > 0:
            return 0
        res = await self._client.get("/api/v1/public/articles", params={"page_size": limit})
        if not res.ok or not isinstance(res.data, list):
            return 0
        indexed = 0
        for item in res.data:
            if not isinstance(item, dict):
                continue
            aid = item.get("id")
            if isinstance(aid, int) and aid > 0:
                outcome = await self._indexer.reindex_article(aid, version=1)
                if outcome == "upserted":
                    indexed += 1
        logger.info("[v2.rag.worker] initial backfill indexed %d public articles", indexed)
        return indexed

    async def sync_once(self) -> SyncSummary:
        return await self._indexer.sync_once(limit=50)
