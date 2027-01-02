"""PostgreSQL-native + in-memory `article_chunk` hybrid RRF store (ADR-0041 S4)."""

from __future__ import annotations

import contextlib
import math
import weakref
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Literal, Protocol

from pgvector import Vector
from pgvector.psycopg import register_vector_async

from agent.v2.rag.chunking import ArticleChunk
from agent.v2.rag.tokenization import query_features

_PG_CHUNK_SCHEMA = """
CREATE EXTENSION IF NOT EXISTS vector;
CREATE TABLE IF NOT EXISTS article_chunk (
    article_id      INTEGER NOT NULL,
    chunk_no        INTEGER NOT NULL,
    title           TEXT NOT NULL,
    heading_path    TEXT[] NOT NULL DEFAULT '{}',
    content         TEXT NOT NULL,
    tsv             TSVECTOR NOT NULL,
    embedding       VECTOR,
    category_id     INTEGER,
    tags            TEXT[] NOT NULL DEFAULT '{}',
    article_version BIGINT NOT NULL DEFAULT 1,
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (article_id, chunk_no)
);
ALTER TABLE article_chunk ADD COLUMN IF NOT EXISTS category_id INTEGER;
ALTER TABLE article_chunk ADD COLUMN IF NOT EXISTS tags TEXT[] NOT NULL DEFAULT '{}';
CREATE INDEX IF NOT EXISTS article_chunk_tsv_gin
    ON article_chunk USING GIN (tsv);
CREATE INDEX IF NOT EXISTS article_chunk_article_idx
    ON article_chunk (article_id);
CREATE INDEX IF NOT EXISTS article_chunk_category_idx
    ON article_chunk (category_id);
CREATE INDEX IF NOT EXISTS article_chunk_tags_gin
    ON article_chunk USING GIN (tags);
"""


@dataclass(frozen=True)
class ChunkHit:
    """Single article-level hit returned by hybrid SQL / in-memory retrieval."""

    article_id: int
    title: str
    section_path: str
    snippet: str
    rrf_score: float
    lexical_score: float | None = None
    vector_score: float | None = None

    def to_semantic_hit(self, *, route: str = "pg_hybrid") -> dict[str, Any]:
        scores: dict[str, float] = {}
        if self.lexical_score is not None:
            scores["bm25"] = self.lexical_score
        if self.vector_score is not None:
            scores["vector"] = self.vector_score
        return {
            "id": self.article_id,
            "title": self.title,
            "section_path": self.section_path,
            "snippet": self.snippet[:360],
            "scores": scores,
            "route": route,
        }


class ChunkStore(Protocol):
    """Storage & hybrid retrieval contract for `article_chunk`."""

    async def setup(self) -> None: ...

    async def upsert_article(
        self,
        article_id: int,
        chunks: Sequence[ArticleChunk],
        *,
        version: int,
    ) -> bool:
        """Replace chunks for one article if `version` is not older than stored version."""
        ...

    async def delete_article(self, article_id: int, *, version: int | None = None) -> bool: ...

    async def hybrid_search(
        self,
        query: str,
        *,
        query_vector: Sequence[float] | None = None,
        top_k: int = 5,
        rrf_k: int = 60,
        category_id: int | None = None,
        tag: str = "",
    ) -> list[ChunkHit]: ...


def _cosine(a: Sequence[float], b: Sequence[float]) -> float:
    if len(a) != len(b) or not a:
        return 0.0
    dot = sum(x * y for x, y in zip(a, b, strict=True))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na <= 0.0 or nb <= 0.0:
        return 0.0
    return dot / (na * nb)


def _build_pg_or_tsquery(terms: Sequence[str]) -> str:
    cleaned = [
        "".join(ch for ch in t if ch.isalnum() or ord(ch) > 127)
        for t in dict.fromkeys(terms)
    ]
    valid = [t for t in cleaned if t][:24]
    return " | ".join(valid)


class InMemoryChunkStore:
    """In-memory `ChunkStore` with version guards and exact RRF fusion for offline tests."""

    def __init__(self) -> None:
        self._chunks: dict[int, list[ArticleChunk]] = {}
        self._versions: dict[int, int] = {}

    async def setup(self) -> None:
        return None

    async def upsert_article(
        self,
        article_id: int,
        chunks: Sequence[ArticleChunk],
        *,
        version: int,
    ) -> bool:
        prev = self._versions.get(article_id, -1)
        if version < prev:
            return False
        self._versions[article_id] = version
        self._chunks[article_id] = list(chunks)
        return True

    async def delete_article(self, article_id: int, *, version: int | None = None) -> bool:
        prev = self._versions.get(article_id, -1)
        if version is not None and version < prev:
            return False
        if version is not None:
            self._versions[article_id] = version
        return self._chunks.pop(article_id, None) is not None

    def _rank_candidates(
        self,
        terms: set[str],
        query_vector: Sequence[float] | None,
        *,
        use_title_boost: bool = True,
        mode: Literal["hybrid", "lexical", "vector"] = "hybrid",
        category_id: int | None = None,
        tag: str = "",
    ) -> tuple[list[tuple[float, ArticleChunk]], list[tuple[float, ArticleChunk]]]:
        use_lex = mode in ("hybrid", "lexical")
        use_vec = mode in ("hybrid", "vector") and query_vector is not None
        tag_needle = tag.strip().lower()
        lex_ranked: list[tuple[float, ArticleChunk]] = []
        vec_ranked: list[tuple[float, ArticleChunk]] = []
        for chunk_list in self._chunks.values():
            for chunk in chunk_list:
                if category_id is not None and chunk.category_id != category_id:
                    continue
                if tag_needle and tag_needle not in {t.strip().lower() for t in chunk.tags}:
                    continue
                if use_lex and terms:
                    doc_tokens = chunk.lexical_tokens.split()
                    body_hits = sum(1 for tok in doc_tokens if tok in terms)
                    title_hits = 0
                    if use_title_boost and chunk.title_tokens:
                        title_hits = sum(1 for tok in chunk.title_tokens.split() if tok in terms)
                    weighted_hits = float(body_hits) + 3.0 * float(title_hits)
                    if weighted_hits > 0.0:
                        score = weighted_hits / math.sqrt(max(1, len(doc_tokens)))
                        lex_ranked.append((score, chunk))
                if use_vec and query_vector is not None and chunk.embedding is not None:
                    sim = _cosine(query_vector, chunk.embedding)
                    if sim > 0.0:
                        vec_ranked.append((sim, chunk))
        lex_ranked.sort(key=lambda pair: pair[0], reverse=True)
        vec_ranked.sort(key=lambda pair: pair[0], reverse=True)
        return lex_ranked, vec_ranked

    async def hybrid_search(
        self,
        query: str,
        *,
        query_vector: Sequence[float] | None = None,
        top_k: int = 5,
        rrf_k: int = 60,
        mode: Literal["hybrid", "lexical", "vector"] = "hybrid",
        use_title_boost: bool = True,
        category_id: int | None = None,
        tag: str = "",
    ) -> list[ChunkHit]:
        lex_ranked, vec_ranked = self._rank_candidates(
            set(query_features(query)),
            query_vector,
            use_title_boost=use_title_boost,
            mode=mode,
            category_id=category_id,
            tag=tag,
        )
        fused: dict[tuple[int, int], tuple[float, float | None, float | None, ArticleChunk]] = {}
        for rank, (score, chunk) in enumerate(lex_ranked[: top_k * 4], start=1):
            fused[(chunk.article_id, chunk.chunk_no)] = (1.0 / (rrf_k + rank), score, None, chunk)
        for rank, (sim, chunk) in enumerate(vec_ranked[: top_k * 4], start=1):
            key = (chunk.article_id, chunk.chunk_no)
            rrf = 1.0 / (rrf_k + rank)
            if key in fused:
                prev_rrf, prev_lex, _, ch = fused[key]
                fused[key] = (prev_rrf + rrf, prev_lex, sim, ch)
            else:
                fused[key] = (rrf, None, sim, chunk)

        best_by_article: dict[int, ChunkHit] = {}
        for rrf, lex_s, vec_s, ch in sorted(fused.values(), key=lambda x: x[0], reverse=True):
            if ch.article_id in best_by_article:
                continue
            eff_vec = vec_s
            if (
                eff_vec is None
                and mode in ("hybrid", "vector")
                and query_vector is not None
                and ch.embedding is not None
            ):
                eff_vec = _cosine(query_vector, ch.embedding)
            best_by_article[ch.article_id] = ChunkHit(
                article_id=ch.article_id,
                title=ch.title,
                section_path=" > ".join(ch.heading_path),
                snippet=ch.content[:360],
                rrf_score=rrf,
                lexical_score=lex_s,
                vector_score=eff_vec,
            )
            if len(best_by_article) >= top_k:
                break
        return list(best_by_article.values())


class PostgresChunkStore:
    """Single-query SQL hybrid RRF store over PostgreSQL `tsvector` + `pgvector`."""

    def __init__(self, pool: Any) -> None:
        self._pool = pool
        self._registered_conns: weakref.WeakSet[Any] = weakref.WeakSet()

    async def _register_vector(self, conn: Any) -> None:
        if not hasattr(conn, "adapters"):
            return
        if conn in self._registered_conns:
            return
        await register_vector_async(conn)
        with contextlib.suppress(TypeError):
            self._registered_conns.add(conn)

    async def setup(self) -> None:
        statements = [stmt.strip() for stmt in _PG_CHUNK_SCHEMA.split(";") if stmt.strip()]
        async with self._pool.connection() as conn:
            for stmt in statements:
                await conn.execute(stmt)
            await self._register_vector(conn)

    async def upsert_article(
        self,
        article_id: int,
        chunks: Sequence[ArticleChunk],
        *,
        version: int,
    ) -> bool:
        async with self._pool.connection() as conn, conn.transaction():
            await self._register_vector(conn)
            cur = await conn.execute(
                "SELECT COALESCE(MAX(article_version), -1) AS v "
                "FROM article_chunk WHERE article_id = %s",
                (article_id,),
            )
            row = await cur.fetchone()
            if row and int(row["v"]) > version:
                return False
            await conn.execute("DELETE FROM article_chunk WHERE article_id = %s", (article_id,))
            insert_sql = """
                INSERT INTO article_chunk (
                    article_id, chunk_no, title, heading_path, content,
                    tsv, embedding, category_id, tags, article_version, updated_at
                ) VALUES (
                    %s, %s, %s, %s, %s,
                    setweight(to_tsvector('simple', %s), 'A')
                      || setweight(to_tsvector('simple', %s), 'C'),
                    %s::vector, %s, %s, %s, now()
                )
            """
            for ch in chunks:
                vec_param = Vector(list(ch.embedding)) if ch.embedding is not None else None
                norm_tags = [t.strip().lower() for t in ch.tags if t.strip()]
                await conn.execute(
                    insert_sql,
                    (
                        ch.article_id,
                        ch.chunk_no,
                        ch.title,
                        list(ch.heading_path),
                        ch.content,
                        ch.title_tokens,
                        ch.lexical_tokens,
                        vec_param,
                        ch.category_id,
                        norm_tags,
                        version,
                    ),
                )
        return True

    async def delete_article(self, article_id: int, *, version: int | None = None) -> bool:
        async with self._pool.connection() as conn:
            if version is not None:
                cur = await conn.execute(
                    "DELETE FROM article_chunk WHERE article_id = %s AND article_version <= %s",
                    (article_id, version),
                )
            else:
                cur = await conn.execute(
                    "DELETE FROM article_chunk WHERE article_id = %s",
                    (article_id,),
                )
            return int(cur.rowcount or 0) > 0

    async def hybrid_search(
        self,
        query: str,
        *,
        query_vector: Sequence[float] | None = None,
        top_k: int = 5,
        rrf_k: int = 60,
        mode: Literal["hybrid", "lexical", "vector"] = "hybrid",
        category_id: int | None = None,
        tag: str = "",
    ) -> list[ChunkHit]:
        use_lex = mode in ("hybrid", "lexical")
        use_vec = mode in ("hybrid", "vector") and query_vector is not None
        tsq = _build_pg_or_tsquery(query_features(query)) if use_lex else ""
        cand_limit = max(10, top_k * 4)
        vec_param = (
            Vector(list(query_vector))
            if (use_vec and query_vector is not None)
            else None
        )
        if not tsq and vec_param is None:
            return []
        tag_norm = tag.strip().lower()

        sql = """
            WITH lex_top AS (
                SELECT article_id, chunk_no,
                       ts_rank_cd(tsv, to_tsquery('simple', %s)) AS lex_score
                FROM article_chunk
                WHERE %s <> '' AND tsv @@ to_tsquery('simple', %s)
                  AND (%s::integer IS NULL OR category_id = %s::integer)
                  AND (%s = '' OR tags @> ARRAY[%s]::text[])
                ORDER BY lex_score DESC, article_id DESC, chunk_no ASC
                LIMIT %s
            ),
            lex AS (
                SELECT article_id, chunk_no, lex_score,
                       ROW_NUMBER() OVER (
                           ORDER BY lex_score DESC, article_id DESC, chunk_no ASC
                       ) AS lex_rank
                FROM lex_top
            ),
            vec_top AS (
                SELECT article_id, chunk_no,
                       1.0 - (embedding <=> %s::vector) AS vec_score,
                       embedding <=> %s::vector AS vec_dist
                FROM article_chunk
                WHERE %s::vector IS NOT NULL AND embedding IS NOT NULL
                  AND (%s::integer IS NULL OR category_id = %s::integer)
                  AND (%s = '' OR tags @> ARRAY[%s]::text[])
                ORDER BY embedding <=> %s::vector ASC
                LIMIT %s
            ),
            vec AS (
                SELECT article_id, chunk_no, vec_score,
                       ROW_NUMBER() OVER (ORDER BY vec_dist ASC) AS vec_rank
                FROM vec_top
            ),
            fused AS (
                SELECT COALESCE(l.article_id, v.article_id) AS article_id,
                       COALESCE(l.chunk_no, v.chunk_no) AS chunk_no,
                       COALESCE(1.0 / (%s + l.lex_rank), 0.0)
                         + COALESCE(1.0 / (%s + v.vec_rank), 0.0) AS rrf_score,
                       l.lex_score,
                       v.vec_score
                FROM lex l
                FULL OUTER JOIN vec v
                  ON l.article_id = v.article_id AND l.chunk_no = v.chunk_no
            ),
            ranked AS (
                SELECT f.article_id, c.title, c.heading_path, c.content,
                       f.rrf_score, f.lex_score,
                       COALESCE(
                           f.vec_score,
                           CASE WHEN %s::vector IS NOT NULL AND c.embedding IS NOT NULL
                                THEN 1.0 - (c.embedding <=> %s::vector)
                           END
                       ) AS vec_score,
                       ROW_NUMBER() OVER (
                           PARTITION BY f.article_id ORDER BY f.rrf_score DESC
                       ) AS per_art
                FROM fused f
                JOIN article_chunk c
                  ON c.article_id = f.article_id AND c.chunk_no = f.chunk_no
            )
            SELECT article_id, title, heading_path, content, rrf_score, lex_score, vec_score
            FROM ranked
            WHERE per_art = 1
            ORDER BY rrf_score DESC
            LIMIT %s
        """
        params = (
            tsq, tsq, tsq, category_id, category_id, tag_norm, tag_norm, cand_limit,
            vec_param, vec_param, vec_param, category_id, category_id, tag_norm, tag_norm,
            vec_param, cand_limit,
            rrf_k, rrf_k,
            vec_param, vec_param,
            top_k,
        )
        async with self._pool.connection() as conn:
            await self._register_vector(conn)
            cur = await conn.execute(sql, params)
            rows = await cur.fetchall()
        return [
            ChunkHit(
                article_id=int(r["article_id"]),
                title=str(r["title"]),
                section_path=" > ".join(r.get("heading_path") or []),
                snippet=str(r["content"])[:360],
                rrf_score=float(r["rrf_score"]),
                lexical_score=float(r["lex_score"]) if r.get("lex_score") is not None else None,
                vector_score=float(r["vec_score"]) if r.get("vec_score") is not None else None,
            )
            for r in rows
        ]
