"""HMAC-signed HTTP settlement callback from Agent runs to Rust host (ADR-0041)."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import time
from typing import Literal

import httpx

from agent.v2.client import _host_base_url
from agent.v2.runs.models import RunRecord
from agent.v2.runs.routes import parse_thread_id
from config.settings import settings

logger = logging.getLogger(__name__)

_RETRY_DELAYS_S = (0.2, 0.5, 1.0)


def _settlement_secret() -> str:
    return settings.agent_assertion_secret.strip()


def sign_internal_body(
    body: bytes,
    *,
    secret: str | None = None,
    timestamp: str | None = None,
) -> str:
    """Compute `sha256=<hex>` over `<timestamp>.<body>` (or raw `<body>` if timestamp omitted)."""
    key = (secret if secret is not None else _settlement_secret()).encode("utf-8")
    message = f"{timestamp.strip()}.".encode("ascii") + body if timestamp else body
    digest = hmac.new(key, message, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def _extract_conversation_id(thread_id: str) -> int:
    try:
        _, cid = parse_thread_id(thread_id)
        return cid
    except Exception:  # noqa: BLE001
        return 0


class HttpRunSettler:
    """Delivers idempotent `POST /api/v1/internal/runs/{run_id}/settle` callbacks with retry."""

    def __init__(
        self,
        *,
        base_url: str | None = None,
        secret: str | None = None,
        timeout: float = 5.0,
        transport: httpx.AsyncBaseTransport | None = None,
        retry_delays: tuple[float, ...] = _RETRY_DELAYS_S,
    ) -> None:
        self._base_url = (base_url or _host_base_url()).rstrip("/")
        self._secret = secret
        self._timeout = float(timeout)
        self._transport = transport
        self._retry_delays = retry_delays

    async def settle(
        self,
        run: RunRecord,
        *,
        outcome: Literal["commit", "refund"],
        preview: str = "",
    ) -> None:
        secret = self._secret if self._secret is not None else _settlement_secret()
        if not secret:
            return
        payload = {
            "outcome": outcome,
            "conversation_id": _extract_conversation_id(run.thread_id),
            "preview": preview[:200],
            "reply": preview[:65536] if outcome == "commit" else "",
        }
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        ts = str(int(time.time()))
        signature = sign_internal_body(body, secret=secret, timestamp=ts)
        url = f"{self._base_url}/api/v1/internal/runs/{run.run_id}/settle"
        headers = {
            "Content-Type": "application/json",
            "X-Internal-Timestamp": ts,
            "X-Internal-Signature": signature,
        }
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(self._timeout),
            transport=self._transport,
            trust_env=False,
        ) as client:
            for attempt in range(len(self._retry_delays) + 1):
                try:
                    resp = await client.post(url, content=body, headers=headers)
                    if resp.status_code < 500:
                        if not resp.is_success:
                            logger.warning(
                                "[v2.runs.settler] rejected run=%s status=%d",
                                run.run_id,
                                resp.status_code,
                            )
                        return
                except httpx.HTTPError as exc:
                    logger.warning(
                        "[v2.runs.settler] attempt=%d failed for run=%s: %s",
                        attempt + 1,
                        run.run_id,
                        exc,
                    )
                if attempt < len(self._retry_delays):
                    await asyncio.sleep(self._retry_delays[attempt])
