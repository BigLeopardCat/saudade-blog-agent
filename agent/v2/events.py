"""Cursor-based consumer for Rust `/api/v1/internal/events` outbox (ADR-0041 & ADR-0042)."""

from __future__ import annotations

import logging
import os
from typing import Any, Protocol

import httpx
from pydantic import BaseModel, Field

from agent.v2.client import _host_base_url
from config.settings import settings

logger = logging.getLogger(__name__)

_PG_CURSOR_SCHEMA = """
CREATE TABLE IF NOT EXISTS agent_event_cursor (
    consumer_name TEXT PRIMARY KEY,
    last_seq      BIGINT NOT NULL DEFAULT 0,
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);
"""


def _internal_token() -> str:
    return (
        os.environ.get("RAG_WEBHOOK_SECRET", "").strip()
        or settings.agent_assertion_secret.strip()
    )


class DomainEvent(BaseModel):
    """Normalized event emitted by Rust `domain_event` outbox."""

    seq: int = Field(..., ge=1)
    event_type: str
    entity_type: str
    entity_id: int
    actor_uid: int | None = None
    version: int = 1
    payload: dict[str, Any] = Field(default_factory=dict)
    created_at: str = ""


class CursorStore(Protocol):
    """Persistent consumer watermark store (one cursor per consumer, e.g. `rag` or `steward`)."""

    async def setup(self) -> None: ...

    async def get_cursor(self, consumer_name: str) -> int: ...

    async def save_cursor(self, consumer_name: str, seq: int) -> None: ...


class InMemoryCursorStore:
    def __init__(self) -> None:
        self._cursors: dict[str, int] = {}

    async def setup(self) -> None:
        return None

    async def get_cursor(self, consumer_name: str) -> int:
        return self._cursors.get(consumer_name, 0)

    async def save_cursor(self, consumer_name: str, seq: int) -> None:
        prev = self._cursors.get(consumer_name, 0)
        if seq > prev:
            self._cursors[consumer_name] = seq


class PostgresCursorStore:
    def __init__(self, pool: Any) -> None:
        self._pool = pool

    async def setup(self) -> None:
        async with self._pool.connection() as conn:
            await conn.execute(_PG_CURSOR_SCHEMA)

    async def get_cursor(self, consumer_name: str) -> int:
        sql = "SELECT last_seq FROM agent_event_cursor WHERE consumer_name = %s"
        async with self._pool.connection() as conn:
            cur = await conn.execute(sql, (consumer_name,))
            row = await cur.fetchone()
        return int(row["last_seq"]) if row else 0

    async def save_cursor(self, consumer_name: str, seq: int) -> None:
        sql = """
            INSERT INTO agent_event_cursor (consumer_name, last_seq, updated_at)
            VALUES (%s, %s, now())
            ON CONFLICT (consumer_name)
            DO UPDATE SET last_seq = GREATEST(agent_event_cursor.last_seq, EXCLUDED.last_seq),
                          updated_at = now()
        """
        async with self._pool.connection() as conn:
            await conn.execute(sql, (consumer_name, seq))


class DomainEventClient:
    """Polls Rust `GET /api/v1/internal/events` using a monotonic per-consumer cursor."""

    def __init__(
        self,
        *,
        consumer_name: str,
        cursor_store: CursorStore | None = None,
        base_url: str | None = None,
        token: str | None = None,
        timeout: float = 8.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.consumer_name = consumer_name
        self.cursor_store: CursorStore = cursor_store or InMemoryCursorStore()
        self._base_url = (base_url or _host_base_url()).rstrip("/")
        self._token = token
        self._timeout = float(timeout)
        self._transport = transport

    async def fetch_batch(
        self,
        *,
        prefix: str = "",
        limit: int = 50,
    ) -> tuple[list[DomainEvent], int, bool]:
        """Fetch next batch after stored cursor without advancing watermark yet."""
        secret = self._token if self._token is not None else _internal_token()
        if not secret:
            return [], await self.cursor_store.get_cursor(self.consumer_name), False

        after_seq = await self.cursor_store.get_cursor(self.consumer_name)
        params: dict[str, Any] = {"after_seq": after_seq, "limit": max(1, min(limit, 200))}
        if prefix.strip():
            params["prefix"] = prefix.strip()

        url = f"{self._base_url}/api/v1/internal/events"
        headers = {"Authorization": f"Bearer {secret}", "Accept": "application/json"}
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(self._timeout),
            transport=self._transport,
            trust_env=False,
        ) as client:
            resp = await client.get(url, params=params, headers=headers)
        if not resp.is_success:
            logger.warning(
                "[v2.events] poll failed consumer=%s status=%d",
                self.consumer_name,
                resp.status_code,
            )
            return [], after_seq, False

        body = resp.json()
        data = body.get("data") if isinstance(body, dict) else None
        if not isinstance(data, dict):
            return [], after_seq, False
        raw_items = data.get("items") or []
        events = [DomainEvent.model_validate(item) for item in raw_items if isinstance(item, dict)]
        next_seq = int(data.get("next_after_seq") or after_seq)
        has_more = bool(data.get("has_more", False))
        return events, next_seq, has_more

    async def acknowledge(self, seq: int) -> None:
        """Advance stored watermark after caller has durably processed events up to `seq`."""
        await self.cursor_store.save_cursor(self.consumer_name, seq)
