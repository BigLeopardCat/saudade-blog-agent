"""Transient & billing LLM fallback middleware with circuit breaker and OTel telemetry.

Fails over on transient provider/network failures (402/408/429/5xx, timeouts, transport
drops) as well as provider billing/subscription exhaustion 403s. Generic client errors
(400/401/403/422), programming bugs, cancellations, and LangGraph `GraphBubbleUp`
interrupts always propagate untouched.
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Any

import httpx
import openai
from langchain.agents.middleware import AgentMiddleware, ModelRequest, ModelResponse
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage
from langgraph.errors import GraphBubbleUp

logger = logging.getLogger(__name__)

TRANSIENT_HTTP_STATUS_CODES: frozenset[int] = frozenset({402, 408, 429, 500, 502, 503, 504})
_BILLING_403_MARKERS: tuple[str, ...] = (
    "subscription",
    "payment",
    "billing",
    "insufficient_quota",
    "quota exceeded",
    "out of credit",
    "credit balance",
    "account balance",
    "plan ended",
)


def _extract_status_code(exc: BaseException) -> int | None:
    code = getattr(exc, "status_code", None)
    if isinstance(code, int):
        return code
    resp = getattr(exc, "response", None)
    resp_code = getattr(resp, "status_code", None)
    return resp_code if isinstance(resp_code, int) else None


def _is_provider_billing_403(exc: BaseException) -> bool:
    parts = [str(exc)]
    body = getattr(exc, "body", None)
    if body is not None:
        parts.append(str(body))
    combined = " ".join(parts).lower()
    return any(marker in combined for marker in _BILLING_403_MARKERS)


def is_fallback_eligible_error(exc: BaseException) -> bool:
    """Return True for transient network/provider failures and provider billing 403s."""
    if isinstance(exc, (GraphBubbleUp, asyncio.CancelledError, KeyboardInterrupt, SystemExit)):
        return False
    if isinstance(
        exc,
        (
            TimeoutError,
            ConnectionError,
            httpx.TimeoutException,
            httpx.TransportError,
            openai.APITimeoutError,
            openai.APIConnectionError,
            openai.RateLimitError,
            openai.InternalServerError,
        ),
    ):
        return True
    status = _extract_status_code(exc)
    if status is None:
        return False
    if status in TRANSIENT_HTTP_STATUS_CODES:
        return True
    return status == 403 and _is_provider_billing_403(exc)


def _model_label(model: Any) -> str:
    for attr in ("model_name", "model", "_llm_type"):
        val = getattr(model, attr, None)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return type(model).__name__


def _format_error_reason(exc: BaseException) -> str:
    status = _extract_status_code(exc)
    name = type(exc).__name__
    return f"{name}(http={status})" if status is not None else name


def _record_otel_fallback(
    *,
    primary_model: str,
    selected_model: str,
    reason: str,
    succeeded: bool,
) -> None:
    try:
        from opentelemetry import trace

        span = trace.get_current_span()
        if span is not None and span.is_recording():
            span.set_attribute("llm.fallback.triggered", True)
            span.set_attribute("llm.fallback.primary_model", primary_model)
            span.set_attribute("llm.fallback.selected_model", selected_model)
            span.set_attribute("llm.fallback.reason", reason)
            span.set_attribute("llm.fallback.succeeded", succeeded)
    except Exception:  # noqa: BLE001
        return


@dataclass
class FallbackStats:
    """Process-local telemetry counters and primary circuit breaker state."""

    triggered: int = 0
    succeeded: int = 0
    failed: int = 0
    circuit_short_circuits: int = 0
    consecutive_primary_failures: int = 0
    circuit_open_until: float = 0.0
    last_reason: str = ""
    last_fallback_model: str = ""
    last_triggered_at: float = 0.0

    def __post_init__(self) -> None:
        self._lock = threading.Lock()

    def is_circuit_open(self, *, now: float | None = None) -> bool:
        cur = time.monotonic() if now is None else now
        with self._lock:
            return self.circuit_open_until > cur

    def record_primary_success(self) -> None:
        with self._lock:
            self.consecutive_primary_failures = 0
            self.circuit_open_until = 0.0

    def record_primary_failure(
        self,
        *,
        threshold: int = 3,
        cooldown_s: float = 60.0,
        now: float | None = None,
    ) -> bool:
        """Increment failure streak and open circuit when `threshold` is reached."""
        cur = time.monotonic() if now is None else now
        with self._lock:
            self.consecutive_primary_failures += 1
            if threshold > 0 and self.consecutive_primary_failures >= threshold:
                self.circuit_open_until = cur + max(1.0, cooldown_s)
                return True
            return False

    def record_circuit_short_circuit(self) -> None:
        with self._lock:
            self.circuit_short_circuits += 1

    def record_success(self, *, reason: str, fallback_model: str) -> None:
        with self._lock:
            self.triggered += 1
            self.succeeded += 1
            self.last_reason = reason
            self.last_fallback_model = fallback_model
            self.last_triggered_at = time.time()

    def record_failure(self, *, reason: str, fallback_model: str) -> None:
        with self._lock:
            self.triggered += 1
            self.failed += 1
            self.last_reason = reason
            self.last_fallback_model = fallback_model
            self.last_triggered_at = time.time()

    def snapshot(self) -> dict[str, Any]:
        cur = time.monotonic()
        with self._lock:
            return {
                "triggered": self.triggered,
                "succeeded": self.succeeded,
                "failed": self.failed,
                "circuit_open": self.circuit_open_until > cur,
                "circuit_short_circuits": self.circuit_short_circuits,
                "consecutive_primary_failures": self.consecutive_primary_failures,
                "last_reason": self.last_reason,
                "last_fallback_model": self.last_fallback_model,
                "last_triggered_at": self.last_triggered_at,
            }


def _strip_provider_specific_settings(request: ModelRequest[Any]) -> ModelRequest[Any]:
    settings_map = getattr(request, "model_settings", None)
    if not isinstance(settings_map, dict) or not settings_map:
        return request
    cleaned = {
        k: v
        for k, v in settings_map.items()
        if k not in {"extra_body", "prompt_cache_key", "prompt_cache_retention"}
    }
    if cleaned == settings_map:
        return request
    return request.override(model_settings=cleaned)


class ResilientModelFallbackMiddleware(AgentMiddleware[Any, Any, Any]):
    """Automatic failover across fallback chat models with primary circuit breaker."""

    def __init__(
        self,
        fallback_models: Sequence[BaseChatModel],
        *,
        stats: FallbackStats | None = None,
        circuit_failure_threshold: int = 3,
        circuit_cooldown_s: float = 60.0,
        clock: Callable[[], float] | None = None,
    ) -> None:
        super().__init__()
        self.fallback_models: tuple[BaseChatModel, ...] = tuple(fallback_models)
        self.stats = stats if stats is not None else FallbackStats()
        self._circuit_threshold = max(0, int(circuit_failure_threshold))
        self._circuit_cooldown_s = float(circuit_cooldown_s)
        self._clock = clock or time.monotonic

    def _try_fallbacks_sync(
        self,
        request: ModelRequest[Any],
        handler: Callable[[ModelRequest[Any]], ModelResponse[Any]],
        primary_exc: Exception | None,
        *,
        reason_override: str = "",
    ) -> ModelResponse[Any] | AIMessage:
        primary_name = _model_label(request.model)
        reason = reason_override or (
            _format_error_reason(primary_exc) if primary_exc is not None else "circuit_open"
        )
        last_exc: Exception | None = primary_exc
        last_target = ""
        base_req = _strip_provider_specific_settings(request)
        for fallback_model in self.fallback_models:
            target = _model_label(fallback_model)
            last_target = target
            logger.warning(
                "[v2.fallback] primary=%s bypassed/failed (%s); routing to %s",
                primary_name,
                reason,
                target,
            )
            try:
                result = handler(base_req.override(model=fallback_model))
            except Exception as exc:  # noqa: BLE001
                if not is_fallback_eligible_error(exc):
                    self.stats.record_failure(reason=reason, fallback_model=target)
                    _record_otel_fallback(
                        primary_model=primary_name,
                        selected_model=target,
                        reason=reason,
                        succeeded=False,
                    )
                    raise
                last_exc = exc
                continue
            self.stats.record_success(reason=reason, fallback_model=target)
            _record_otel_fallback(
                primary_model=primary_name,
                selected_model=target,
                reason=reason,
                succeeded=True,
            )
            return result
        self.stats.record_failure(reason=reason, fallback_model=last_target)
        _record_otel_fallback(
            primary_model=primary_name,
            selected_model=last_target,
            reason=reason,
            succeeded=False,
        )
        if last_exc is not None:
            raise last_exc
        raise RuntimeError(f"All fallback models exhausted ({reason})")

    async def _try_fallbacks_async(
        self,
        request: ModelRequest[Any],
        handler: Callable[[ModelRequest[Any]], Awaitable[ModelResponse[Any]]],
        primary_exc: Exception | None,
        *,
        reason_override: str = "",
    ) -> ModelResponse[Any] | AIMessage:
        primary_name = _model_label(request.model)
        reason = reason_override or (
            _format_error_reason(primary_exc) if primary_exc is not None else "circuit_open"
        )
        last_exc: Exception | None = primary_exc
        last_target = ""
        base_req = _strip_provider_specific_settings(request)
        for fallback_model in self.fallback_models:
            target = _model_label(fallback_model)
            last_target = target
            logger.warning(
                "[v2.fallback] primary=%s bypassed/failed (%s); routing to %s",
                primary_name,
                reason,
                target,
            )
            try:
                result = await handler(base_req.override(model=fallback_model))
            except Exception as exc:  # noqa: BLE001
                if not is_fallback_eligible_error(exc):
                    self.stats.record_failure(reason=reason, fallback_model=target)
                    _record_otel_fallback(
                        primary_model=primary_name,
                        selected_model=target,
                        reason=reason,
                        succeeded=False,
                    )
                    raise
                last_exc = exc
                continue
            self.stats.record_success(reason=reason, fallback_model=target)
            _record_otel_fallback(
                primary_model=primary_name,
                selected_model=target,
                reason=reason,
                succeeded=True,
            )
            return result
        self.stats.record_failure(reason=reason, fallback_model=last_target)
        _record_otel_fallback(
            primary_model=primary_name,
            selected_model=last_target,
            reason=reason,
            succeeded=False,
        )
        if last_exc is not None:
            raise last_exc
        raise RuntimeError(f"All fallback models exhausted ({reason})")

    def wrap_model_call(
        self,
        request: ModelRequest[Any],
        handler: Callable[[ModelRequest[Any]], ModelResponse[Any]],
    ) -> ModelResponse[Any] | AIMessage:
        if self.fallback_models and self.stats.is_circuit_open(now=self._clock()):
            self.stats.record_circuit_short_circuit()
            return self._try_fallbacks_sync(
                request, handler, None, reason_override="circuit_open"
            )
        try:
            result = handler(request)
            self.stats.record_primary_success()
            return result
        except Exception as exc:  # noqa: BLE001
            if not self.fallback_models or not is_fallback_eligible_error(exc):
                raise
            self.stats.record_primary_failure(
                threshold=self._circuit_threshold,
                cooldown_s=self._circuit_cooldown_s,
                now=self._clock(),
            )
            return self._try_fallbacks_sync(request, handler, exc)

    async def awrap_model_call(
        self,
        request: ModelRequest[Any],
        handler: Callable[[ModelRequest[Any]], Awaitable[ModelResponse[Any]]],
    ) -> ModelResponse[Any] | AIMessage:
        if self.fallback_models and self.stats.is_circuit_open(now=self._clock()):
            self.stats.record_circuit_short_circuit()
            return await self._try_fallbacks_async(
                request, handler, None, reason_override="circuit_open"
            )
        try:
            result = await handler(request)
            self.stats.record_primary_success()
            return result
        except Exception as exc:  # noqa: BLE001
            if not self.fallback_models or not is_fallback_eligible_error(exc):
                raise
            self.stats.record_primary_failure(
                threshold=self._circuit_threshold,
                cooldown_s=self._circuit_cooldown_s,
                now=self._clock(),
            )
            return await self._try_fallbacks_async(request, handler, exc)
