"""Checkpointer lifecycle & single-track `article_chunk` RAG adapter for Saudade Agent v2."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.checkpoint.memory import MemorySaver

from agent.v2.rag.store import ChunkStore
from agent.v2.rag.worker import embed_texts_openai_compatible
from agent.v2.redaction import redact_secrets
from agent.v2.runs.store import InMemoryRunStore, PostgresRunStore, RunStore
from config.settings import settings

logger = logging.getLogger(__name__)

# Calibrated via 70-case Pareto gate sweep on single-track PostgreSQL `article_chunk`
# (42 articles / 1,016 boundary-aware chunks, contextual header + BGE query_prefix +
# COALESCE true cosine on lexical-only hits): Hit@1=93.0%, Hit@3=94.7%, Recall@5=82.9%,
# MRR@10=0.9357, NDCG@5=0.8469, negative rejection=84.6%. See `docs/v2/rag-baseline-v2.2.md`.
MIN_VECTOR_SCORE = 0.62
MIN_LEXICAL_STRONG_SCORE = 0.80
MIN_HYBRID_VECTOR_WITH_STRONG_LEX = 0.54
MIN_LEXICAL_ONLY_SCORE = 0.60
LOW_CONFIDENCE_TOP_SCORE = 0.65

_active_chunk_store: ChunkStore | None = None
_active_chunk_loop: asyncio.AbstractEventLoop | None = None


def register_chunk_search_runtime(
    store: ChunkStore | None,
    loop: asyncio.AbstractEventLoop | None,
) -> None:
    """Bind the live `PostgresChunkStore` and event loop for single-track RAG queries."""
    global _active_chunk_store, _active_chunk_loop
    _active_chunk_store = store
    _active_chunk_loop = loop


def clear_chunk_search_runtime() -> None:
    register_chunk_search_runtime(None, None)


def _hybrid_vector_enabled() -> bool:
    return bool(
        settings.rag_hybrid_enabled
        and settings.embedding_base_url.strip()
        and settings.embedding_model.strip()
    )


def rag_route_status() -> dict[str, object]:
    """Report single-track `article_chunk` retrieval readiness for `/health`."""
    store_ready = _active_chunk_store is not None
    embed_ready = _hybrid_vector_enabled()
    if store_ready and embed_ready:
        state = "pg_hybrid_ready"
    elif store_ready:
        state = "pg_lexical_only"
    else:
        state = "unconfigured"
    return {
        "enabled": store_ready,
        "active": store_ready and embed_ready,
        "missing": 0,
        "state": state,
    }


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
    lex = scores.get("bm25") if scores.get("bm25") is not None else scores.get("lexical")
    vec = scores.get("vector")
    lex_f = float(lex) if isinstance(lex, int | float) and not isinstance(lex, bool) else None
    vec_f = float(vec) if isinstance(vec, int | float) and not isinstance(vec, bool) else None
    if vec_f is not None:
        if vec_f >= MIN_VECTOR_SCORE:
            return True
        return (
            lex_f is not None
            and lex_f >= MIN_LEXICAL_STRONG_SCORE
            and vec_f >= MIN_HYBRID_VECTOR_WITH_STRONG_LEX
        )
    if lex_f is not None:
        return lex_f >= MIN_LEXICAL_ONLY_SCORE
    return True


def _extract_top_score(items: list[dict[str, Any]]) -> float | None:
    best: float | None = None
    for item in items:
        scores = item.get("scores")
        if not isinstance(scores, Mapping):
            continue
        for key in ("vector", "lexical", "bm25"):
            val = scores.get(key)
            if isinstance(val, int | float) and not isinstance(val, bool):
                fv = float(val)
                if best is None or fv > best:
                    best = fv
    return round(best, 4) if best is not None else None


def record_rag_miss(
    query: str,
    *,
    mode: str,
    raw_count: int,
    kept_count: int,
    top_score: float | None,
    base_dir: Path | None = None,
) -> Path | None:
    """Append a redacted zero-hit or low-confidence RAG query to `{trace_dir}/rag_misses.jsonl`."""
    cleaned = " ".join(query.split()).strip()
    if not cleaned:
        return None
    if kept_count == 0:
        reason = "zero_hit"
    elif top_score is not None and top_score < LOW_CONFIDENCE_TOP_SCORE:
        reason = "low_confidence"
    else:
        return None
    target = (base_dir or Path(settings.trace_dir)) / "rag_misses.jsonl"
    record = {
        "ts": datetime.now(UTC).isoformat(timespec="seconds"),
        "query": redact_secrets(cleaned, profile="strict")[:120],
        "mode": mode,
        "raw_count": raw_count,
        "kept_count": kept_count,
        "top_score": top_score,
        "reason": reason,
    }
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n")
        return target
    except OSError:
        return None


async def _query_chunk_store(
    store: ChunkStore,
    query: str,
    limit: int,
    *,
    category_id: int | None = None,
    tag: str = "",
) -> tuple[list[dict[str, Any]], str, int, float | None]:
    query_vec: list[float] | None = None
    route_mode = "pg_lexical"
    if _hybrid_vector_enabled():
        try:
            vecs = await embed_texts_openai_compatible([query], input_kind="query")
            if vecs:
                query_vec = vecs[0]
                route_mode = "pg_hybrid"
        except Exception as exc:  # noqa: BLE001
            logger.warning("[v2.rag] query embedding unavailable, falling back to lexical: %s", exc)

    raw_hits = await store.hybrid_search(
        query,
        query_vector=query_vec,
        top_k=limit,
        rrf_k=max(1, int(settings.rrf_k)),
        category_id=category_id,
        tag=tag,
    )
    raw_items = [hit.to_semantic_hit(route=route_mode) for hit in raw_hits[:limit]]
    kept = [item for item in raw_items if passes_relevance_gate(item.get("scores"))]
    top_score = _extract_top_score(kept or raw_items)
    return kept, route_mode, len(raw_hits), top_score


async def async_semantic_search(
    query: str,
    limit: int = 5,
    *,
    category_id: int | None = None,
    tag: str = "",
) -> list[dict[str, Any]]:
    """Async-native single-track PostgreSQL `article_chunk` search (zero thread-hopping)."""
    store = _active_chunk_store
    if store is None:
        return []
    t0 = time.perf_counter()
    try:
        results, route_mode, raw_count, top_score = await asyncio.wait_for(
            _query_chunk_store(store, query, limit, category_id=category_id, tag=tag),
            timeout=8.0,
        )
    except Exception as exc:  # noqa: BLE001
        logger.debug("[v2.rag] single-track article_chunk search skipped: %s", exc)
        return []

    elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
    logger.info(
        "[v2.rag] query=%r mode=%s raw=%d kept=%d top=%s elapsed_ms=%.1f",
        query[:60],
        route_mode,
        raw_count,
        len(results),
        top_score,
        elapsed_ms,
    )
    record_rag_miss(
        query,
        mode=route_mode,
        raw_count=raw_count,
        kept_count=len(results),
        top_score=top_score,
    )
    return results


def default_semantic_search(
    query: str,
    limit: int = 5,
    *,
    category_id: int | None = None,
    tag: str = "",
) -> list[dict[str, Any]]:
    """Sync bridge to single-track PostgreSQL `article_chunk` search."""
    store = _active_chunk_store
    loop = _active_chunk_loop
    if store is None or loop is None or loop.is_closed():
        return []
    try:
        future = asyncio.run_coroutine_threadsafe(
            async_semantic_search(query, limit, category_id=category_id, tag=tag),
            loop,
        )
        return future.result(timeout=8.5)
    except Exception as exc:  # noqa: BLE001
        logger.debug("[v2.rag] single-track article_chunk sync bridge skipped: %s", exc)
        return []
