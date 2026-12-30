"""HMAC-signed HTTP settlement callback from Agent runs to Rust host (ADR-0041)."""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import time
from typing import Literal

import httpx
from tenacity import AsyncRetrying, RetryCallState, retry_if_exception_type, stop_after_attempt

from agent.v2.client import _host_base_url
from agent.v2.runs.models import RunRecord
from agent.v2.runs.routes import parse_thread_id
from config.settings import settings

logger = logging.getLogger(__name__)

_RETRY_DELAYS_S = (0.2, 0.5, 1.0)


def _settlement_secret() -> str:
    return settings.run_settle_secret.strip()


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


def sign_internal_request_headers(
    method: str,
    path_and_query: str,
    body: bytes = b"",
    *,
    secret: str,
    timestamp: int | None = None,
) -> dict[str, str]:
    """Compute endpoint-scoped, timestamped HMAC-SHA256 headers for internal Rust calls.

    Canonical message: `<timestamp>\\n<METHOD>\\n<path_and_query>\\n<body>`.
    """
    ts = str(int(time.time()) if timestamp is None else int(timestamp))
    prefix = f"{ts}\n{method.upper()}\n{path_and_query}\n".encode()
    digest = hmac.new(secret.encode(), prefix + body, hashlib.sha256).hexdigest()
    return {
        "X-Internal-Timestamp": ts,
        "X-Internal-Signature": f"sha256={digest}",
    }


def _extract_conversation_id(thread_id: str) -> int:
    try:
        _, cid = parse_thread_id(thread_id)
        return cid
    except Exception:  # noqa: BLE001
        return 0


class _RetryableSettlementError(Exception):
    """Raised on 5xx settlement responses so tenacity retries them cleanly."""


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
        self._http: httpx.AsyncClient | None = None

    def _get_http(self) -> httpx.AsyncClient:
        if self._http is None or self._http.is_closed:
            self._http = httpx.AsyncClient(
                timeout=httpx.Timeout(self._timeout),
                transport=self._transport,
                trust_env=False,
            )
        return self._http

    async def aclose(self) -> None:
        if self._http is not None and not self._http.is_closed:
            await self._http.aclose()
        self._http = None

    def _wait_delay(self, retry_state: RetryCallState) -> float:
        idx = max(0, retry_state.attempt_number - 1)
        if idx < len(self._retry_delays):
            return self._retry_delays[idx]
        return self._retry_delays[-1] if self._retry_delays else 0.0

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
        url = f"{self._base_url}/api/v1/internal/runs/{run.run_id}/settle"
        attempts = len(self._retry_delays) + 1
        client = self._get_http()
        try:
            async for attempt in AsyncRetrying(
                stop=stop_after_attempt(attempts),
                wait=self._wait_delay,
                retry=retry_if_exception_type((httpx.HTTPError, _RetryableSettlementError)),
                reraise=True,
            ):
                with attempt:
                    ts = str(int(time.time()))
                    headers = {
                        "Content-Type": "application/json",
                        "X-Internal-Timestamp": ts,
                        "X-Internal-Signature": sign_internal_body(
                            body, secret=secret, timestamp=ts
                        ),
                    }
                    resp = await client.post(url, content=body, headers=headers)
                    if resp.status_code == 409 or resp.status_code >= 500:
                        raise _RetryableSettlementError(f"HTTP {resp.status_code}")
                    if not resp.is_success:
                        logger.warning(
                            "[v2.runs.settler] rejected run=%s status=%d",
                            run.run_id,
                            resp.status_code,
                        )
                    return
        except (httpx.HTTPError, _RetryableSettlementError) as exc:
            logger.warning(
                "[v2.runs.settler] exhausted %d attempts for run=%s: %s",
                attempts,
                run.run_id,
                exc,
            )
