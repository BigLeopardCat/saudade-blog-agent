"""Checkpointer lifecycle & semantic RAG search adapter for Saudade Agent v2."""

from __future__ import annotations

import logging
import time
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from typing import Any

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.checkpoint.memory import MemorySaver

from agent.v2.runs.store import InMemoryRunStore, PostgresRunStore, RunStore
from config.settings import settings

logger = logging.getLogger(__name__)

# Calibrated on bge-small-zh-v1.5-q8_0 + bm25s against live blog corpus (36-case eval):
# cross-domain noise peaks <= 0.41 cosine, tech-adjacent hard negatives sit <= 0.523 with weak BM25,
# while genuine semantic/domain matches sit >= 0.53 (or >= 0.42 when backed by strong BM25 >= 4.5).
MIN_VECTOR_SCORE = 0.53
MIN_LEXICAL_STRONG_BM25 = 4.5
MIN_HYBRID_VECTOR_WITH_STRONG_BM25 = 0.42
MIN_BM25_ONLY_SCORE = 2.0


@asynccontextmanager
async def open_v2_persistence(
    dsn: str | None = None,
) -> AsyncIterator[tuple[BaseCheckpointSaver[Any], RunStore]]:
    """Open LangGraph checkpointer and ADR-0041 `RunStore` on a shared PostgreSQL pool."""
    conn_str = (dsn if dsn is not None else settings.checkpoint_dsn).strip()
    if not conn_str:
        logger.info("[v2.persistence] CHECKPOINT_DSN empty; using MemorySaver + InMemoryRunStore")
        store = InMemoryRunStore()
        await store.setup()
        yield MemorySaver(), store
        return

    from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
    from psycopg import AsyncConnection
    from psycopg.rows import DictRow, dict_row
    from psycopg_pool import AsyncConnectionPool

    max_size = max(4, settings.max_concurrent_streams)
    pool: AsyncConnectionPool[AsyncConnection[DictRow]] = AsyncConnectionPool(
        conninfo=conn_str,
        connection_class=AsyncConnection[DictRow],
        min_size=1,
        max_size=max_size,
        timeout=10.0,
        max_idle=300.0,
        check=AsyncConnectionPool.check_connection,
        kwargs={"autocommit": True, "prepare_threshold": 0, "row_factory": dict_row},
        open=False,
    )
    async with pool:
        await pool.open(wait=True, timeout=10.0)
        saver = AsyncPostgresSaver(pool)
        await saver.setup()
        pg_store = PostgresRunStore(pool)
        await pg_store.setup()
        logger.info(
            "[v2.persistence] AsyncPostgresSaver + PostgresRunStore ready (pool max_size=%d)",
            max_size,
        )
        yield saver, pg_store


@asynccontextmanager
async def open_v2_checkpointer(
    dsn: str | None = None,
) -> AsyncIterator[BaseCheckpointSaver[Any]]:
    """Open native LangGraph `AsyncPostgresSaver` when configured, else in-memory saver."""
    async with open_v2_persistence(dsn=dsn) as (saver, _store):
        yield saver


def passes_relevance_gate(scores: Mapping[str, Any] | None) -> bool:
    """Return True if a retrieval hit clears calibrated lexical/vector relevance floors."""
    if not scores:
        return True
    bm25 = scores.get("bm25")
    vec = scores.get("vector")
    bm25_f = float(bm25) if isinstance(bm25, int | float) and not isinstance(bm25, bool) else None
    vec_f = float(vec) if isinstance(vec, int | float) and not isinstance(vec, bool) else None
    if vec_f is not None:
        if vec_f >= MIN_VECTOR_SCORE:
            return True
        return (
            bm25_f is not None
            and bm25_f >= MIN_LEXICAL_STRONG_BM25
            and vec_f >= MIN_HYBRID_VECTOR_WITH_STRONG_BM25
        )
    if bm25_f is not None:
        return bm25_f >= MIN_BM25_ONLY_SCORE
    return True


def _extract_hit_evidence(row: Mapping[str, Any]) -> tuple[str, str, dict[str, float]]:
    """Extract `(section_path, snippet, max_scores)` from a Hybrid RAG document hit."""
    matches = row.get("matches")
    if isinstance(matches, list) and matches and isinstance(matches[0], Mapping):
        top = matches[0]
        raw_path = top.get("section_path")
        section_path = (
            " > ".join(str(p) for p in raw_path if str(p).strip())
            if isinstance(raw_path, list)
            else str(top.get("section") or "")
        )
        excerpt = top.get("excerpt")
        snippet = (
            str(excerpt.get("text") or "").strip()
            if isinstance(excerpt, Mapping)
            else ""
        )
        scores: dict[str, float] = {}
        for match in matches:
            if not isinstance(match, Mapping):
                continue
            raw_scores = match.get("retrieval_scores")
            if not isinstance(raw_scores, Mapping):
                continue
            for key in ("bm25", "vector"):
                val = raw_scores.get(key)
                if isinstance(val, int | float):
                    scores[key] = max(scores.get(key, float("-inf")), float(val))
        return section_path, snippet, scores

    passages = row.get("passages")
    if isinstance(passages, list) and passages and isinstance(passages[0], Mapping):
        return "", str(passages[0].get("text") or "").strip(), {}
    return "", "", {}


def default_semantic_search(query: str, limit: int = 5) -> list[dict[str, Any]]:
    """Bridge Hybrid RAG (BM25 + pgvector RRF) into v2's structured evidence hits."""
    t0 = time.perf_counter()
    try:
        from rag.search import last_route
        from rag.search import search as hybrid_search

        raw_hits = hybrid_search(query, top_k=limit)
        route = last_route()
    except Exception as exc:
        logger.debug("[v2.rag] semantic search fallback skipped: %s", exc)
        return []

    rows = raw_hits[0] if isinstance(raw_hits, tuple) and raw_hits else raw_hits
    if not isinstance(rows, list):
        return []

    results: list[dict[str, Any]] = []
    for row in rows[:limit]:
        if not isinstance(row, Mapping):
            continue
        aid = row.get("id")
        if not isinstance(aid, int) or aid <= 0:
            continue
        section_path, snippet, scores = _extract_hit_evidence(row)
        if not passes_relevance_gate(scores):
            continue
        results.append(
            {
                "id": aid,
                "title": str(row.get("title") or f"文章 #{aid}"),
                "section_path": section_path,
                "snippet": snippet[:280],
                "scores": scores,
                "route": route.get("mode", "unknown"),
            }
        )

    elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
    logger.info(
        "[v2.rag] query=%r mode=%s reason=%s raw=%d kept=%d elapsed_ms=%.1f",
        query[:60],
        route.get("mode"),
        route.get("reason"),
        len(rows),
        len(results),
        elapsed_ms,
    )
    return results
