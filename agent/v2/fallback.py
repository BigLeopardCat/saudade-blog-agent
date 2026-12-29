"""Transient-only LLM fallback middleware with OTel/runtime telemetry.

Unlike generic catch-all fallbacks, this middleware fails over *only* on transient
provider/network failures (408/429/5xx, timeouts, transport drops). Client errors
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


def _extract_status_code(exc: BaseException) -> int | None:
    code = getattr(exc, "status_code", None)
    if isinstance(code, int):
        return code
    resp = getattr(exc, "response", None)
    resp_code = getattr(resp, "status_code", None)
    return resp_code if isinstance(resp_code, int) else None


def is_fallback_eligible_error(exc: BaseException) -> bool:
    """Return True strictly for transient provider/network failures safe to fail over."""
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
    if status is not None:
        return status in TRANSIENT_HTTP_STATUS_CODES
    return False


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
    """Process-local telemetry counters for model fallback events."""

    triggered: int = 0
    succeeded: int = 0
    failed: int = 0
    last_reason: str = ""
    last_fallback_model: str = ""
    last_triggered_at: float = 0.0

    def __post_init__(self) -> None:
        self._lock = threading.Lock()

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
        with self._lock:
            return {
                "triggered": self.triggered,
                "succeeded": self.succeeded,
                "failed": self.failed,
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
    """Automatic failover across fallback chat models strictly on transient errors."""

    def __init__(
        self,
        fallback_models: Sequence[BaseChatModel],
        *,
        stats: FallbackStats | None = None,
    ) -> None:
        super().__init__()
        self.fallback_models: tuple[BaseChatModel, ...] = tuple(fallback_models)
        self.stats = stats if stats is not None else FallbackStats()

    def _try_fallbacks_sync(
        self,
        request: ModelRequest[Any],
        handler: Callable[[ModelRequest[Any]], ModelResponse[Any]],
        primary_exc: Exception,
    ) -> ModelResponse[Any] | AIMessage:
        primary_name = _model_label(request.model)
        reason = _format_error_reason(primary_exc)
        last_exc: Exception = primary_exc
        last_target = ""
        base_req = _strip_provider_specific_settings(request)
        for fallback_model in self.fallback_models:
            target = _model_label(fallback_model)
            last_target = target
            logger.warning(
                "[v2.fallback] primary=%s failed (%s); failing over to %s",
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
        raise last_exc

    async def _try_fallbacks_async(
        self,
        request: ModelRequest[Any],
        handler: Callable[[ModelRequest[Any]], Awaitable[ModelResponse[Any]]],
        primary_exc: Exception,
    ) -> ModelResponse[Any] | AIMessage:
        primary_name = _model_label(request.model)
        reason = _format_error_reason(primary_exc)
        last_exc: Exception = primary_exc
        last_target = ""
        base_req = _strip_provider_specific_settings(request)
        for fallback_model in self.fallback_models:
            target = _model_label(fallback_model)
            last_target = target
            logger.warning(
                "[v2.fallback] primary=%s failed (%s); failing over to %s",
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
        raise last_exc

    def wrap_model_call(
        self,
        request: ModelRequest[Any],
        handler: Callable[[ModelRequest[Any]], ModelResponse[Any]],
    ) -> ModelResponse[Any] | AIMessage:
        try:
            return handler(request)
        except Exception as exc:  # noqa: BLE001
            if not self.fallback_models or not is_fallback_eligible_error(exc):
                raise
            return self._try_fallbacks_sync(request, handler, exc)

    async def awrap_model_call(
        self,
        request: ModelRequest[Any],
        handler: Callable[[ModelRequest[Any]], Awaitable[ModelResponse[Any]]],
    ) -> ModelResponse[Any] | AIMessage:
        try:
            return await handler(request)
        except Exception as exc:  # noqa: BLE001
            if not self.fallback_models or not is_fallback_eligible_error(exc):
                raise
            return await self._try_fallbacks_async(request, handler, exc)
