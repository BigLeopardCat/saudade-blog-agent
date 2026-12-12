"""Checkpointer lifecycle & semantic RAG search adapter for Saudade Agent v2."""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.checkpoint.memory import MemorySaver

from config.settings import settings

logger = logging.getLogger(__name__)


@asynccontextmanager
async def open_v2_checkpointer(
    dsn: str | None = None,
) -> AsyncIterator[BaseCheckpointSaver[Any]]:
    """Open native LangGraph `AsyncPostgresSaver` when configured, else in-memory saver."""
    conn_str = (dsn if dsn is not None else settings.checkpoint_dsn).strip()
    if not conn_str:
        logger.info("[v2.persistence] CHECKPOINT_DSN empty; using MemorySaver")
        yield MemorySaver()
        return

    from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver

    async with AsyncPostgresSaver.from_conn_string(conn_str) as saver:
        await saver.setup()
        logger.info("[v2.persistence] AsyncPostgresSaver ready")
        yield saver


def default_semantic_search(query: str, limit: int = 5) -> list[dict[str, Any]]:
    """Bridge existing Hybrid RAG (BM25 + pgvector) into v2's clean `{id, title, snippet}` shape."""
    try:
        from rag.search import search as hybrid_search

        raw_hits = hybrid_search(query, top_k=limit)
    except Exception as exc:
        logger.debug("[v2.rag] semantic search fallback skipped: %s", exc)
        return []

    results: list[dict[str, Any]] = []
    rows = raw_hits[0] if isinstance(raw_hits, tuple) and raw_hits else raw_hits
    if not isinstance(rows, list):
        return []
    for row in rows[:limit]:
        if not isinstance(row, dict):
            continue
        aid = row.get("id")
        if not isinstance(aid, int) or aid <= 0:
            continue
        passages = row.get("passages") or []
        snippet = ""
        if isinstance(passages, list) and passages and isinstance(passages[0], dict):
            snippet = str(passages[0].get("text") or "")
        results.append(
            {
                "id": aid,
                "title": str(row.get("title") or f"文章 #{aid}"),
                "snippet": snippet[:220],
            }
        )
    return results
