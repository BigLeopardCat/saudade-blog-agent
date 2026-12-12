"""HMAC-verified incremental RAG synchronization handler (Rust -> Agent webhook)."""

from __future__ import annotations

import hashlib
import hmac
import logging
import os
from typing import Literal

from pydantic import BaseModel, Field

from config.settings import settings

logger = logging.getLogger(__name__)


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
    """Invalidate the cached RAG corpus and trigger async lexical + vector refresh."""
    refreshed = False
    try:
        from rag.search import invalidate_corpus

        invalidate_corpus()
        refreshed = True
    except Exception as exc:
        logger.warning(
            "[v2.rag_sync] corpus refresh trigger skipped for article %s: %s",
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
