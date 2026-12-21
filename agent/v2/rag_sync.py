"""HMAC-verified incremental RAG synchronization handler (Rust -> Agent webhook)."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import os
from typing import Any, Literal

from pydantic import BaseModel, Field

from config.settings import settings

logger = logging.getLogger(__name__)

_active_rag_worker: Any = None
_active_rag_loop: asyncio.AbstractEventLoop | None = None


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


def _webhook_secret() -> str:
    return (
        os.environ.get("RAG_WEBHOOK_SECRET", "").strip()
        or settings.agent_assertion_secret.strip()
    )


def verify_signature(body: bytes, signature_header: str, *, secret: str | None = None) -> bool:
    """Verify `X-Internal-Signature: sha256=<hex>` in constant time."""
    key = (secret if secret is not None else _webhook_secret()).encode("utf-8")
    if not key:
        return False
    cleaned = signature_header.strip()
    if not cleaned.startswith("sha256="):
        return False
    provided = cleaned.removeprefix("sha256=").strip().lower()
    expected = hmac.new(key, body, hashlib.sha256).hexdigest()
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
                loop.create_task(worker.sync_once())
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
