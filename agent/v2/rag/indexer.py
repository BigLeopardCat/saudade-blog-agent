"""Event-driven single-article incremental RAG indexer (ADR-0041 S4)."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from agent.v2.client import BlogV1Client
from agent.v2.events import DomainEvent, DomainEventClient
from agent.v2.rag.chunking import ArticleChunk, build_embedding_text, chunk_article
from agent.v2.rag.store import ChunkStore

logger = logging.getLogger(__name__)

EmbedFn = Callable[[Sequence[str]], Awaitable[list[list[float]]]]


@dataclass(frozen=True)
class SyncSummary:
    processed: int
    upserted: int
    deleted: int
    skipped_stale: int
    last_seq: int


class IncrementalRagIndexer:
    """Consumes `article.*` events from Rust outbox and reindexes only modified articles."""

    def __init__(
        self,
        *,
        store: ChunkStore,
        blog_client: BlogV1Client,
        event_client: DomainEventClient | None = None,
        embed_fn: EmbedFn | None = None,
    ) -> None:
        self.store = store
        self.blog_client = blog_client
        self.event_client = event_client
        self._embed_fn = embed_fn

    @staticmethod
    def _extract_category(data: Mapping[str, Any]) -> str:
        raw_cat = data.get("category_name") or data.get("category")
        if isinstance(raw_cat, Mapping):
            return str(raw_cat.get("name") or "").strip()
        return str(raw_cat or "").strip()

    @staticmethod
    def _extract_category_id(data: Mapping[str, Any]) -> int | None:
        raw_id = data.get("category_id")
        if isinstance(raw_id, int) and not isinstance(raw_id, bool) and raw_id > 0:
            return raw_id
        raw_cat = data.get("category")
        if isinstance(raw_cat, Mapping):
            cid = raw_cat.get("id")
            if isinstance(cid, int) and not isinstance(cid, bool) and cid > 0:
                return cid
        return None

    async def index_article_payload(
        self, article_id: int, data: Mapping[str, Any], *, version: int
    ) -> str:
        """Chunk, optionally embed, and upsert one pre-fetched article payload."""
        title = str(data.get("title") or f"文章 #{article_id}")
        content = str(data.get("content") or "")
        summary = str(data.get("summary") or data.get("description") or "")
        category = self._extract_category(data)
        category_id = self._extract_category_id(data)
        raw_tags = data.get("tags") or []
        tags = [str(t) for t in raw_tags if str(t).strip()]

        chunks = chunk_article(
            article_id=article_id,
            title=title,
            content=content,
            summary=summary,
            tags=tags,
            category=category,
            category_id=category_id,
            version=version,
        )
        if self._embed_fn is not None and chunks:
            vectors = await self._embed_fn([build_embedding_text(c) for c in chunks])
            chunks = [
                ArticleChunk(
                    article_id=ch.article_id,
                    chunk_no=ch.chunk_no,
                    title=ch.title,
                    heading_path=ch.heading_path,
                    content=ch.content,
                    lexical_tokens=ch.lexical_tokens,
                    title_tokens=ch.title_tokens,
                    article_version=ch.article_version,
                    embedding=vec,
                    category_id=ch.category_id,
                    category=ch.category,
                    tags=ch.tags,
                )
                for ch, vec in zip(chunks, vectors, strict=True)
            ]

        applied = await self.store.upsert_article(article_id, chunks, version=version)
        return "upserted" if applied else "skipped_stale"

    async def reindex_article(self, article_id: int, *, version: int) -> str:
        """Fetch and reindex one public article; delete chunks if no longer public."""
        res = await self.blog_client.get(f"/api/v1/public/articles/{article_id}")
        if not res.ok:
            if res.status in {403, 404}:
                await self.store.delete_article(article_id, version=version)
                return "deleted"
            logger.warning(
                "[v2.rag.indexer] fetch article #%d failed (status=%d): %s",
                article_id,
                res.status,
                res.error_message,
            )
            return "error"

        data = res.data if isinstance(res.data, dict) else {}
        return await self.index_article_payload(article_id, data, version=version)

    async def apply_event(self, event: DomainEvent) -> str:
        """Apply a single `article.upserted` or `article.deleted` event."""
        if event.event_type == "article.deleted":
            removed = await self.store.delete_article(event.entity_id, version=event.version)
            return "deleted" if removed else "skipped_stale"
        if event.event_type == "article.upserted":
            return await self.reindex_article(event.entity_id, version=event.version)
        return "ignored"

    async def sync_once(self, *, limit: int = 50) -> SyncSummary:
        """Pull one batch of `article.*` outbox events, apply, and advance cursor."""
        if self.event_client is None:
            return SyncSummary(processed=0, upserted=0, deleted=0, skipped_stale=0, last_seq=0)
        events, next_seq, _has_more = await self.event_client.fetch_batch(
            prefix="article.", limit=limit
        )
        upserted = 0
        deleted = 0
        skipped = 0
        last_ok_seq = 0
        for ev in events:
            outcome = await self.apply_event(ev)
            if outcome == "error":
                break
            if outcome == "upserted":
                upserted += 1
            elif outcome == "deleted":
                deleted += 1
            elif outcome == "skipped_stale":
                skipped += 1
            last_ok_seq = ev.seq
        ack_seq = last_ok_seq if last_ok_seq > 0 else (next_seq if not events else 0)
        if ack_seq > 0:
            await self.event_client.acknowledge(ack_seq)
        return SyncSummary(
            processed=upserted + deleted + skipped,
            upserted=upserted,
            deleted=deleted,
            skipped_stale=skipped,
            last_seq=ack_seq,
        )
