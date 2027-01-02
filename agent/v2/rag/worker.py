"""Background S4 incremental RAG worker consuming Rust `domain_event` outbox."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

import httpx

from agent.v2.client import BlogV1Client
from agent.v2.events import DomainEventClient, PostgresCursorStore
from agent.v2.rag.indexer import IncrementalRagIndexer, SyncSummary
from agent.v2.rag.store import PostgresChunkStore
from agent.v2.runs.settler import sign_internal_request_headers
from config.settings import settings

logger = logging.getLogger(__name__)


_MAX_EMBED_CHARS = 480
_RETRY_EMBED_CHARS = 240
_EMBED_CLIENT: httpx.AsyncClient | None = None
_EMBED_CLIENT_TIMEOUT: float | None = None
_EMBED_CLIENT_LOOP: asyncio.AbstractEventLoop | None = None


@dataclass(frozen=True)
class EmbeddingProfile:
    """Metadata loaded from `EMBEDDING_PROFILE` JSON (e.g. BGE query/document prefixes)."""

    query_prefix: str = ""
    document_prefix: str = ""
    max_tokens: int = 512


_PROFILE_CACHE: tuple[str, float, EmbeddingProfile] | None = None


def load_embedding_profile(profile_path: str | None = None) -> EmbeddingProfile:
    """Load `EMBEDDING_PROFILE` JSON with mtime caching; returns empty defaults if absent."""
    global _PROFILE_CACHE
    raw_path = (
        profile_path if profile_path is not None else settings.embedding_profile
    ).strip()
    explicit_q = settings.embedding_query_prefix.strip()
    if not raw_path:
        return EmbeddingProfile(query_prefix=explicit_q)
    path = Path(raw_path)
    try:
        mtime = path.stat().st_mtime
        if (
            _PROFILE_CACHE is not None
            and _PROFILE_CACHE[0] == raw_path
            and _PROFILE_CACHE[1] == mtime
        ):
            cached = _PROFILE_CACHE[2]
            if explicit_q and cached.query_prefix != explicit_q:
                return EmbeddingProfile(
                    query_prefix=explicit_q,
                    document_prefix=cached.document_prefix,
                    max_tokens=cached.max_tokens,
                )
            return cached
        parsed = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(parsed, dict):
            q_pref = explicit_q or str(parsed.get("query_prefix") or "")
            d_pref = str(parsed.get("document_prefix") or "")
            max_tok = int(parsed.get("max_tokens") or 512)
            prof = EmbeddingProfile(
                query_prefix=q_pref,
                document_prefix=d_pref,
                max_tokens=max(64, max_tok),
            )
            _PROFILE_CACHE = (raw_path, mtime, prof)
            return prof
    except Exception:  # noqa: BLE001
        logger.debug("[v2.rag.worker] failed to load embedding profile %r", raw_path)
    return EmbeddingProfile(query_prefix=explicit_q)


def format_embedding_input(
    text: str,
    *,
    input_kind: Literal["document", "query"] = "document",
    profile: EmbeddingProfile | None = None,
) -> str:
    """Prepend profile-defined query/document instruction prefix without duplicating it."""
    prof = profile if profile is not None else load_embedding_profile()
    prefix = prof.query_prefix if input_kind == "query" else prof.document_prefix
    cleaned = text.strip()
    if not prefix or not cleaned or cleaned.startswith(prefix):
        return cleaned
    return f"{prefix}{cleaned}"


async def _get_pooled_embed_client(timeout_s: float) -> httpx.AsyncClient:
    global _EMBED_CLIENT, _EMBED_CLIENT_TIMEOUT, _EMBED_CLIENT_LOOP
    loop = asyncio.get_running_loop()
    if (
        _EMBED_CLIENT is not None
        and not _EMBED_CLIENT.is_closed
        and timeout_s == _EMBED_CLIENT_TIMEOUT
        and _EMBED_CLIENT_LOOP is loop
    ):
        return _EMBED_CLIENT
    old = _EMBED_CLIENT
    old_loop = _EMBED_CLIENT_LOOP
    _EMBED_CLIENT = httpx.AsyncClient(
        timeout=httpx.Timeout(timeout_s),
        trust_env=False,
    )
    _EMBED_CLIENT_TIMEOUT = timeout_s
    _EMBED_CLIENT_LOOP = loop
    if old is not None and not old.is_closed and old_loop is loop:
        await old.aclose()
    return _EMBED_CLIENT


async def close_embedding_client() -> None:
    """Close the pooled OpenAI-compatible embedding HTTP client on shutdown."""
    global _EMBED_CLIENT, _EMBED_CLIENT_TIMEOUT, _EMBED_CLIENT_LOOP
    client = _EMBED_CLIENT
    _EMBED_CLIENT = None
    _EMBED_CLIENT_TIMEOUT = None
    _EMBED_CLIENT_LOOP = None
    if client is not None and not client.is_closed:
        await client.aclose()


async def _post_embed_batch(
    client: httpx.AsyncClient,
    endpoint: str,
    headers: dict[str, str],
    model: str,
    batch: list[str],
) -> list[list[float]]:
    resp = await client.post(endpoint, json={"model": model, "input": batch}, headers=headers)
    if resp.status_code >= 500:
        shorter = [s[:_RETRY_EMBED_CHARS] for s in batch]
        resp = await client.post(
            endpoint, json={"model": model, "input": shorter}, headers=headers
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


async def embed_texts_openai_compatible(
    texts: Sequence[str],
    *,
    base_url: str | None = None,
    api_key: str | None = None,
    model: str | None = None,
    input_kind: Literal["document", "query"] = "document",
    profile: EmbeddingProfile | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> list[list[float]]:
    """Call local or remote OpenAI-compatible `/v1/embeddings` endpoint with safe batching."""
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
    batch_size = max(1, int(settings.embedding_batch_size))
    active_profile = profile if profile is not None else load_embedding_profile()
    formatted = [
        format_embedding_input(t, input_kind=input_kind, profile=active_profile)
        for t in texts
    ]
    clipped = [t[:_MAX_EMBED_CHARS] for t in formatted]
    out: list[list[float]] = []
    timeout_s = float(settings.embedding_timeout)
    if transport is not None:
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(timeout_s),
            transport=transport,
            trust_env=False,
        ) as client:
            for i in range(0, len(clipped), batch_size):
                out.extend(
                    await _post_embed_batch(
                        client, endpoint, headers, mdl, clipped[i : i + batch_size]
                    )
                )
        return out

    client = await _get_pooled_embed_client(timeout_s)
    for i in range(0, len(clipped), batch_size):
        out.extend(
            await _post_embed_batch(
                client, endpoint, headers, mdl, clipped[i : i + batch_size]
            )
        )
    return out


def _article_version_ms(item: dict[str, Any]) -> int:
    raw = str(item.get("updated_at") or item.get("updatedAt") or "").strip()
    if raw:
        normalized = raw.replace("Z", "+00:00")
        try:
            dt = datetime.fromisoformat(normalized)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=UTC)
            ms = int(dt.timestamp() * 1000)
            if ms > 0:
                return ms
        except ValueError:
            pass
    return int(time.time() * 1000)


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
        self._sync_lock = asyncio.Lock()
        self._sync_dirty = False

    async def setup(self) -> None:
        await self._store.setup()
        await self._cursor_store.setup()

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    async def _indexed_article_versions(self) -> dict[int, int | None]:
        async with self._pool.connection() as conn:
            cur = await conn.execute(
                "SELECT article_id, MAX(article_version) AS v "
                "FROM article_chunk GROUP BY article_id"
            )
            rows = await cur.fetchall()
        out: dict[int, int | None] = {}
        for r in rows:
            if r and r.get("article_id") is not None:
                raw_v = r.get("v")
                out[int(r["article_id"])] = int(raw_v) if raw_v is not None else None
        return out

    async def _fetch_internal_export_page(
        self, secret: str, *, after_id: int, limit: int
    ) -> dict[str, Any] | None:
        http = self._client._get_client()
        base = self._client._base_url.rstrip("/")
        path_and_query = f"/api/v1/internal/rag/articles?after_id={after_id}&limit={limit}"
        headers = sign_internal_request_headers("GET", path_and_query, secret=secret)
        try:
            resp = await http.get(f"{base}{path_and_query}", headers=headers)
        except Exception:  # noqa: BLE001
            logger.warning(
                "[v2.rag.worker] internal batch export unavailable; falling back to public list"
            )
            return None
        if not resp.is_success:
            return None
        payload = resp.json()
        data = payload.get("data") if isinstance(payload, dict) else None
        return data if isinstance(data, dict) else None

    @staticmethod
    def _needs_reindex(existing: dict[int, int | None], aid: int, version: int) -> bool:
        if aid not in existing:
            return True
        prev = existing[aid]
        return prev is not None and prev < version

    async def _upsert_export_items(
        self,
        items: list[Any],
        existing: dict[int, int | None],
        seen_live: set[int],
    ) -> int:
        indexed = 0
        for item in items:
            if not isinstance(item, dict):
                continue
            aid = item.get("id")
            if not isinstance(aid, int) or aid <= 0:
                continue
            seen_live.add(aid)
            version = _article_version_ms(item)
            if not self._needs_reindex(existing, aid, version):
                continue
            try:
                outcome = await self._indexer.index_article_payload(aid, item, version=version)
                if outcome == "upserted":
                    indexed += 1
                    existing[aid] = version
            except Exception:  # noqa: BLE001
                logger.warning(
                    "[v2.rag.worker] batch backfill article=%d failed", aid, exc_info=True
                )
        return indexed

    async def _prune_orphans(
        self, existing: dict[int, int | None], seen_live: set[int]
    ) -> int:
        removed = 0
        for stale_id in list(existing):
            if stale_id in seen_live:
                continue
            try:
                if await self._store.delete_article(stale_id):
                    removed += 1
            except Exception:  # noqa: BLE001
                logger.warning(
                    "[v2.rag.worker] orphan cleanup article=%d failed", stale_id, exc_info=True
                )
        return removed

    async def _backfill_from_internal_export(
        self,
        existing: dict[int, int | None],
        *,
        limit: int,
        max_pages: int,
        force: bool = False,
    ) -> tuple[int, int] | None:
        secret = (
            os.environ.get("RAG_WEBHOOK_SECRET", "").strip()
            or settings.rag_webhook_secret.strip()
        )
        if not secret:
            return None
        indexed = 0
        seen_live: set[int] = set()
        after_id = 0
        completed_full_scan = False
        effective_existing = {} if force else existing
        for _ in range(max(1, max_pages)):
            data = await self._fetch_internal_export_page(secret, after_id=after_id, limit=limit)
            if data is None or not isinstance(data.get("items"), list):
                return None
            indexed += await self._upsert_export_items(data["items"], effective_existing, seen_live)
            has_more = bool(data.get("has_more"))
            next_after = data.get("next_after_id")
            if not has_more or not isinstance(next_after, int) or next_after <= after_id:
                completed_full_scan = not has_more
                break
            after_id = next_after

        removed = await self._prune_orphans(existing, seen_live) if completed_full_scan else 0
        return indexed, removed

    async def backfill_if_empty(
        self, *, limit: int = 50, max_pages: int = 40, force: bool = False
    ) -> int:
        """Backfill missing/stale public articles and prune orphans across all pages."""
        existing = await self._indexed_article_versions()
        batch_result = await self._backfill_from_internal_export(
            existing, limit=limit, max_pages=max_pages, force=force
        )
        if batch_result is not None:
            indexed, removed = batch_result
            if indexed or removed:
                logger.info(
                    "[v2.rag.worker] batch backfill indexed=%d removed_orphans=%d force=%s",
                    indexed,
                    removed,
                    force,
                )
            return indexed

        effective_existing = {} if force else existing
        indexed = 0
        for page in range(1, max(1, max_pages) + 1):
            res = await self._client.get(
                "/api/v1/public/articles", params={"page": page, "page_size": limit}
            )
            if not res.ok or not isinstance(res.data, list) or not res.data:
                break
            for item in res.data:
                if not isinstance(item, dict):
                    continue
                aid = item.get("id")
                version = _article_version_ms(item)
                if (
                    isinstance(aid, int)
                    and aid > 0
                    and self._needs_reindex(effective_existing, aid, version)
                ):
                    try:
                        outcome = await self._indexer.reindex_article(aid, version=version)
                        if outcome == "upserted":
                            indexed += 1
                            effective_existing[aid] = version
                    except Exception:  # noqa: BLE001
                        logger.warning(
                            "[v2.rag.worker] backfill article=%d failed", aid, exc_info=True
                        )
            if len(res.data) < limit:
                break
        if indexed:
            logger.info("[v2.rag.worker] backfill indexed %d public articles", indexed)
        return indexed

    async def sync_once(self) -> SyncSummary:
        """Serialize outbox sync passes and coalesce overlapping webhook/tick triggers."""
        if self._sync_lock.locked():
            self._sync_dirty = True
            return SyncSummary(processed=0, upserted=0, deleted=0, skipped_stale=0, last_seq=0)
        async with self._sync_lock:
            total_processed = 0
            total_upserted = 0
            total_deleted = 0
            total_skipped = 0
            last_seq = 0
            while True:
                self._sync_dirty = False
                summary = await self._indexer.sync_once(limit=50)
                total_processed += summary.processed
                total_upserted += summary.upserted
                total_deleted += summary.deleted
                total_skipped += summary.skipped_stale
                if summary.last_seq > 0:
                    last_seq = summary.last_seq
                if not self._sync_dirty:
                    break
            return SyncSummary(
                processed=total_processed,
                upserted=total_upserted,
                deleted=total_deleted,
                skipped_stale=total_skipped,
                last_seq=last_seq,
            )
