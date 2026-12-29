"""HMAC-verified incremental RAG synchronization handler (Rust -> Agent webhook)."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import os
import time
from typing import Any, Literal

from pydantic import BaseModel, Field

from config.settings import settings

logger = logging.getLogger(__name__)

_active_rag_worker: Any = None
_active_rag_loop: asyncio.AbstractEventLoop | None = None
_pending_sync_tasks: set[asyncio.Task[Any]] = set()


def _on_sync_task_done(task: asyncio.Task[Any]) -> None:
    _pending_sync_tasks.discard(task)
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        logger.warning("[v2.rag_sync] background sync_once failed: %s", exc)


def register_rag_worker(worker: Any, loop: asyncio.AbstractEventLoop | None) -> None:
    """Bind the live `IncrementalRagWorker` so HMAC webhooks trigger immediate outbox sync."""
    global _active_rag_worker, _active_rag_loop
    _active_rag_worker = worker
    _active_rag_loop = loop


def clear_rag_worker() -> None:
    register_rag_worker(None, None)


class RagWebhookEvent(BaseModel):
    event: Literal["upsert", "delete"]
    article_id: int = Field(..., gt=0)
    updated_at: str = ""


_MAX_TIMESTAMP_SKEW_S = 60


def _webhook_secret() -> str:
    return (
        os.environ.get("RAG_WEBHOOK_SECRET", "").strip()
        or settings.rag_webhook_secret.strip()
    )


def verify_signature(
    body: bytes,
    signature_header: str,
    *,
    timestamp_header: str = "",
    secret: str | None = None,
    now_ts: int | None = None,
) -> bool:
    """Verify `X-Internal-Timestamp` (±60s) and `X-Internal-Signature: sha256=<hex>`."""
    key = (secret if secret is not None else _webhook_secret()).encode("utf-8")
    if not key:
        return False
    ts_str = timestamp_header.strip()
    try:
        ts_val = int(ts_str)
    except ValueError:
        return False
    ref_now = int(time.time()) if now_ts is None else now_ts
    if abs(ref_now - ts_val) > _MAX_TIMESTAMP_SKEW_S:
        return False
    cleaned = signature_header.strip()
    if not cleaned.startswith("sha256="):
        return False
    provided = cleaned.removeprefix("sha256=").strip().lower()
    message = f"{ts_str}.".encode("ascii") + body
    expected = hmac.new(key, message, hashlib.sha256).hexdigest()
    return hmac.compare_digest(provided, expected)


def handle_rag_event(payload: RagWebhookEvent) -> dict[str, object]:
    """Schedule immediate single-track `article_chunk` incremental sync on HMAC webhook."""
    refreshed = False
    worker = _active_rag_worker
    loop = _active_rag_loop
    if worker is not None and loop is not None and not loop.is_closed():
        try:
            running: asyncio.AbstractEventLoop | None = None
            try:
                running = asyncio.get_running_loop()
            except RuntimeError:
                running = None
            if running is loop:
                task = loop.create_task(worker.sync_once())
                _pending_sync_tasks.add(task)
                task.add_done_callback(_on_sync_task_done)
            else:
                asyncio.run_coroutine_threadsafe(worker.sync_once(), loop)
            refreshed = True
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "[v2.rag_sync] immediate sync schedule failed for article %s: %s",
                payload.article_id,
                exc,
            )
    logger.info(
        "[v2.rag_sync] accepted %s event for article_id=%s updated_at=%s refreshed=%s",
        payload.event,
        payload.article_id,
        payload.updated_at,
        refreshed,
    )
    return {
        "status": "accepted",
        "event": payload.event,
        "article_id": payload.article_id,
        "refresh_scheduled": refreshed,
    }
