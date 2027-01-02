"""OpenTelemetry GenAI semantic conventions & OTLP/HTTP exporter built on `opentelemetry-sdk`.

Constructs real OpenTelemetry `ReadableSpan`s with accurate per-tool start/end timing
and exports OTLP/HTTP JSON to Langfuse (`/api/public/otel/v1/traces`) or any OTLP collector.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import time
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor, SpanExporter, SpanExportResult
from opentelemetry.trace import (
    SpanContext,
    SpanKind,
    Status,
    StatusCode,
    TraceFlags,
    set_span_in_context,
)

from agent.v2.redaction import redact_secrets
from agent.version import get_version
from config.settings import settings

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class OtlpConfig:
    """Resolved OTLP/HTTP destination and auth headers."""

    endpoint: str
    headers: dict[str, str]
    service_name: str = "saudade-blog-agent"


def _normalize_trace_id(raw: str) -> str:
    """Deterministically normalize a trace ID into a 32-char lowercase hex W3C/Langfuse ID."""
    cleaned = raw.strip().lower()
    if len(cleaned) == 32 and all(ch in "0123456789abcdef" for ch in cleaned):
        return cleaned
    hex_only = "".join(ch for ch in cleaned if ch in "0123456789abcdef")
    if hex_only:
        return hex_only[:32].ljust(32, "0")
    return uuid.uuid4().hex


def _resolve_langfuse_host(
    source: Mapping[str, str], *, use_settings_fallback: bool = False
) -> str:
    """Resolve Langfuse base URL (`LANGFUSE_BASE_URL` preferred over legacy `LANGFUSE_HOST`)."""
    raw = source.get("LANGFUSE_BASE_URL") or source.get("LANGFUSE_HOST") or ""
    if not raw and use_settings_fallback:
        raw = settings.langfuse_base_url or settings.langfuse_host or ""
    return (raw or "http://127.0.0.1:3001").strip().rstrip("/")


def resolve_otlp_config(env: Mapping[str, str] | None = None) -> OtlpConfig | None:
    """Resolve Langfuse OTLP endpoint first, then generic `OTEL_EXPORTER_OTLP_ENDPOINT`."""
    use_fallback = env is None
    source = env if env is not None else os.environ
    pk = (
        source.get("LANGFUSE_PUBLIC_KEY")
        or (settings.langfuse_public_key if use_fallback else "")
    ).strip()
    sk = (
        source.get("LANGFUSE_SECRET_KEY")
        or (settings.langfuse_secret_key if use_fallback else "")
    ).strip()
    if pk and sk:
        host = _resolve_langfuse_host(source, use_settings_fallback=use_fallback)
        creds = base64.b64encode(f"{pk}:{sk}".encode()).decode("ascii")
        return OtlpConfig(
            endpoint=f"{host}/api/public/otel/v1/traces",
            headers={"Authorization": f"Basic {creds}", "Content-Type": "application/json"},
        )
    generic = (source.get("OTEL_EXPORTER_OTLP_ENDPOINT") or "").strip().rstrip("/")
    if generic:
        url = generic if generic.endswith("/v1/traces") else f"{generic}/v1/traces"
        headers = {"Content-Type": "application/json"}
        extra_auth = (source.get("OTEL_EXPORTER_OTLP_AUTH_HEADER") or "").strip()
        if extra_auth:
            headers["Authorization"] = extra_auth
        return OtlpConfig(endpoint=url, headers=headers)
    return None


class _CollectorExporter(SpanExporter):
    """In-memory OTel SDK exporter capturing finished `ReadableSpan` objects in creation order."""

    def __init__(self) -> None:
        self.spans: list[ReadableSpan] = []

    def export(self, spans: Sequence[ReadableSpan]) -> SpanExportResult:
        self.spans.extend(spans)
        return SpanExportResult.SUCCESS

    def shutdown(self) -> None:
        return None


def _otel_attr(key: str, val: Any) -> dict[str, Any]:
    if isinstance(val, bool):
        return {"key": key, "value": {"boolValue": val}}
    if isinstance(val, int):
        return {"key": key, "value": {"intValue": str(val)}}
    if isinstance(val, float):
        return {"key": key, "value": {"doubleValue": val}}
    return {"key": key, "value": {"stringValue": str(val)}}


def _serialize_readable_span(span: ReadableSpan, *, trace_id_hex: str) -> dict[str, Any]:
    ctx = span.context
    span_id_hex = f"{ctx.span_id:016x}" if ctx is not None else uuid.uuid4().hex[:16]
    parent_id_hex = f"{span.parent.span_id:016x}" if span.parent is not None else None
    start_ns = int(span.start_time or 0)
    end_ns = max(start_ns, int(span.end_time or start_ns))
    status_code = 2 if span.status.status_code == StatusCode.ERROR else 1
    status_obj: dict[str, Any] = {"code": status_code}
    if status_code == 2 and span.status.description:
        status_obj["message"] = span.status.description
    serialized: dict[str, Any] = {
        "traceId": trace_id_hex,
        "spanId": span_id_hex,
        "name": span.name,
        "kind": 1,  # SPAN_KIND_INTERNAL
        "startTimeUnixNano": str(start_ns),
        "endTimeUnixNano": str(end_ns),
        "attributes": [
            _otel_attr(k, v) for k, v in (span.attributes or {}).items() if v is not None
        ],
        "status": status_obj,
    }
    if parent_id_hex:
        serialized["parentSpanId"] = parent_id_hex
    return serialized


def _resolve_child_window(
    call: Mapping[str, Any],
    *,
    root_start_ns: int,
    root_end_ns: int,
    fallback_cursor_ns: int,
) -> tuple[int, int]:
    """Compute real child span timestamps from per-tool `started_ms`/`ended_ms`/`duration_ms`."""
    raw_start = call.get("started_ms")
    raw_end = call.get("ended_ms")
    raw_dur = call.get("duration_ms")
    if isinstance(raw_start, (int, float)) and raw_start >= 0:
        c_start = min(root_end_ns, root_start_ns + int(raw_start) * 1_000_000)
        if isinstance(raw_end, (int, float)) and raw_end >= raw_start:
            c_end = min(root_end_ns, root_start_ns + int(raw_end) * 1_000_000)
        elif isinstance(raw_dur, (int, float)) and raw_dur >= 0:
            c_end = min(root_end_ns, c_start + int(raw_dur) * 1_000_000)
        else:
            c_end = c_start
        return c_start, max(c_start, c_end)
    if isinstance(raw_dur, (int, float)) and raw_dur >= 0:
        c_start = min(root_end_ns, fallback_cursor_ns)
        c_end = min(root_end_ns, c_start + int(raw_dur) * 1_000_000)
        return c_start, max(c_start, c_end)
    return min(root_end_ns, fallback_cursor_ns), min(root_end_ns, fallback_cursor_ns)


def _emit_child_spans(
    tracer: Any,
    root_ctx: Any,
    record: Mapping[str, Any],
    *,
    start_ns: int,
    end_ns: int,
    error_msg: str | None,
) -> None:
    tool_calls = [c for c in (record.get("tool_calls") or []) if isinstance(c, Mapping)]
    tool_windows: list[tuple[Mapping[str, Any], int, int]] = []
    cursor_ns = start_ns
    for call in tool_calls:
        c_start, c_end = _resolve_child_window(
            call,
            root_start_ns=start_ns,
            root_end_ns=end_ns,
            fallback_cursor_ns=cursor_ns,
        )
        tool_windows.append((call, c_start, c_end))
        cursor_ns = max(cursor_ns, c_end)

    rounds = max(0, int(record.get("rounds") or 0))
    if rounds > 0:
        total_tool_ns = sum(max(0, c_end - c_start) for _, c_start, c_end in tool_windows)
        chat_end_ns = max(start_ns + 1_000_000, end_ns - total_tool_ns)
        chat_attrs: dict[str, Any] = {
            "gen_ai.operation.name": "chat",
            "gen_ai.request.model": str(record.get("model") or ""),
            "gen_ai.usage.input_tokens": int(record.get("input_tokens") or 0),
            "gen_ai.usage.output_tokens": int(record.get("output_tokens") or 0),
            "gen_ai.usage.cache_read_input_tokens": int(record.get("cache_read_tokens") or 0),
            "saudade.rounds": rounds,
        }
        cost_usd = record.get("provider_cost_usd")
        if isinstance(cost_usd, (int, float)) and cost_usd >= 0:
            chat_attrs["gen_ai.usage.cost"] = float(cost_usd)
        chat_span = tracer.start_span(
            "gen_ai.chat",
            context=root_ctx,
            kind=SpanKind.INTERNAL,
            attributes=chat_attrs,
            start_time=start_ns,
        )
        chat_span.set_status(
            Status(StatusCode.ERROR, error_msg) if error_msg else Status(StatusCode.OK)
        )
        chat_span.end(end_time=chat_end_ns)

    for call, c_start, c_end in tool_windows:
        t_status = str(call.get("status") or "success")
        t_err = t_status if t_status in {"error", "rejected"} else None
        tool_attrs: dict[str, Any] = {
            "gen_ai.operation.name": "execute_tool",
            "gen_ai.tool.name": str(call.get("name") or ""),
            "gen_ai.tool.call.id": str(call.get("call_id") or ""),
            "saudade.tool.status": t_status,
        }
        arg_keys = call.get("arg_keys")
        if isinstance(arg_keys, list) and arg_keys:
            tool_attrs["saudade.tool.arg_keys"] = ",".join(str(k) for k in arg_keys[:12])
        tool_span = tracer.start_span(
            f"gen_ai.execute_tool:{call.get('name', 'unknown')}",
            context=root_ctx,
            kind=SpanKind.INTERNAL,
            attributes=tool_attrs,
            start_time=c_start,
        )
        tool_span.set_status(Status(StatusCode.ERROR, t_err) if t_err else Status(StatusCode.OK))
        tool_span.end(end_time=c_end)


def build_otlp_payload(
    record: Mapping[str, Any],
    *,
    service_name: str = "saudade-blog-agent",
    now_ns: int | None = None,
) -> dict[str, Any]:
    """Convert a v2 `TurnTrace` record into an OTLP/HTTP `resourceSpans` payload via OTel SDK."""
    end_ns = now_ns if now_ns is not None else time.time_ns()
    duration_ms = max(1, int(record.get("duration_ms") or 1))
    start_ns = end_ns - duration_ms * 1_000_000

    trace_id_hex = _normalize_trace_id(str(record.get("trace_id") or ""))
    error_msg = str(record.get("error") or "") or None

    collector = _CollectorExporter()
    resource = Resource.create(
        {
            "service.name": service_name,
            "saudade.git_sha": str(record.get("sha") or ""),
        }
    )
    provider = TracerProvider(resource=resource)
    provider.add_span_processor(SimpleSpanProcessor(collector))
    app_ver = get_version()
    tracer = provider.get_tracer("saudade.agent", app_ver)

    rounds = max(0, int(record.get("rounds") or 0))
    thread_id = str(record.get("thread_id") or "")
    uid = record.get("uid")
    root_attrs: dict[str, Any] = {
        "gen_ai.operation.name": "agent.run",
        "saudade.model": str(record.get("model") or ""),
        "saudade.thread_id": thread_id,
        "saudade.role": str(record.get("role") or ""),
        "saudade.kind": str(record.get("kind") or "stream"),
        "saudade.status": str(record.get("status") or "ok"),
        "saudade.rounds": rounds,
        "saudade.redaction.count": int(record.get("redaction_count") or 0),
    }
    if thread_id:
        root_attrs["session.id"] = thread_id
        root_attrs["langfuse.session.id"] = thread_id
    if uid is not None and str(uid) != "":
        root_attrs["user.id"] = str(uid)
        root_attrs["langfuse.user.id"] = str(uid)
    msg_preview = str(record.get("message_preview") or "")
    if msg_preview:
        root_attrs["langfuse.trace.input"] = msg_preview
    reply_preview = str(record.get("reply_preview") or "")
    if reply_preview:
        root_attrs["langfuse.trace.output"] = reply_preview
    # Attach gen_ai.usage.* on root ONLY when no child `gen_ai.chat` span will be emitted,
    # avoiding Langfuse double-counting tokens across parent and child observations.
    if rounds == 0:
        root_attrs["gen_ai.request.model"] = str(record.get("model") or "")
        root_attrs["gen_ai.usage.input_tokens"] = int(record.get("input_tokens") or 0)
        root_attrs["gen_ai.usage.output_tokens"] = int(record.get("output_tokens") or 0)
        root_attrs["gen_ai.usage.cache_read_input_tokens"] = int(
            record.get("cache_read_tokens") or 0
        )
    if record.get("ttft_ms") is not None:
        root_attrs["saudade.ttft_ms"] = int(record["ttft_ms"])
    redaction_rules = record.get("redaction_rules")
    if isinstance(redaction_rules, list) and redaction_rules:
        root_attrs["saudade.redaction.rules"] = ",".join(str(r) for r in redaction_rules)
    unverified_links = record.get("unverified_article_links")
    if isinstance(unverified_links, list) and unverified_links:
        root_attrs["saudade.unverified_article_links"] = ",".join(
            str(x) for x in unverified_links[:10]
        )

    root_span = tracer.start_span(
        "agent.run",
        kind=SpanKind.INTERNAL,
        attributes=root_attrs,
        start_time=start_ns,
    )
    root_span.set_status(
        Status(StatusCode.ERROR, error_msg) if error_msg else Status(StatusCode.OK)
    )
    root_ctx = set_span_in_context(root_span)
    root_span.end(end_time=end_ns)

    _emit_child_spans(
        tracer, root_ctx, record, start_ns=start_ns, end_ns=end_ns, error_msg=error_msg
    )

    provider.shutdown()
    serialized_spans = [
        _serialize_readable_span(s, trace_id_hex=trace_id_hex) for s in collector.spans
    ]
    return {
        "resourceSpans": [
            {
                "resource": {
                    "attributes": [
                        _otel_attr(k, v) for k, v in resource.attributes.items()
                    ]
                },
                "scopeSpans": [
                    {
                        "scope": {"name": "saudade.agent", "version": app_ver},
                        "spans": serialized_spans,
                    }
                ],
            }
        ]
    }


_OTLP_HTTP_CLIENT: httpx.AsyncClient | None = None
_OTLP_HTTP_TIMEOUT: float | None = None
_OTLP_HTTP_LOOP: asyncio.AbstractEventLoop | None = None


async def _get_otlp_http_client(timeout_s: float) -> httpx.AsyncClient:
    global _OTLP_HTTP_CLIENT, _OTLP_HTTP_TIMEOUT, _OTLP_HTTP_LOOP
    loop = asyncio.get_running_loop()
    if (
        _OTLP_HTTP_CLIENT is not None
        and not _OTLP_HTTP_CLIENT.is_closed
        and timeout_s == _OTLP_HTTP_TIMEOUT
        and _OTLP_HTTP_LOOP is loop
    ):
        return _OTLP_HTTP_CLIENT
    old = _OTLP_HTTP_CLIENT
    old_loop = _OTLP_HTTP_LOOP
    _OTLP_HTTP_CLIENT = httpx.AsyncClient(
        timeout=httpx.Timeout(timeout_s),
        limits=httpx.Limits(
            max_connections=8,
            max_keepalive_connections=4,
            keepalive_expiry=60.0,
        ),
        trust_env=False,
    )
    _OTLP_HTTP_TIMEOUT = timeout_s
    _OTLP_HTTP_LOOP = loop
    if old is not None and not old.is_closed and old_loop is loop:
        await old.aclose()
    return _OTLP_HTTP_CLIENT


async def close_otlp_http_client() -> None:
    """Close the pooled OTLP/Langfuse HTTP client on application shutdown."""
    global _OTLP_HTTP_CLIENT, _OTLP_HTTP_TIMEOUT, _OTLP_HTTP_LOOP
    client = _OTLP_HTTP_CLIENT
    _OTLP_HTTP_CLIENT = None
    _OTLP_HTTP_TIMEOUT = None
    _OTLP_HTTP_LOOP = None
    if client is not None and not client.is_closed:
        await client.aclose()


async def export_turn_otlp(
    record: Mapping[str, Any],
    *,
    config: OtlpConfig | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
    request_timeout: float = 3.0,
) -> bool:
    """Best-effort async OTLP/HTTP export using a pooled client; False when unconfigured."""
    cfg = config if config is not None else resolve_otlp_config()
    if cfg is None:
        return False
    payload = build_otlp_payload(record, service_name=cfg.service_name)
    try:
        if transport is not None:
            async with httpx.AsyncClient(
                timeout=httpx.Timeout(request_timeout),
                transport=transport,
                trust_env=False,
            ) as client:
                resp = await client.post(cfg.endpoint, json=payload, headers=cfg.headers)
        else:
            client = await _get_otlp_http_client(request_timeout)
            resp = await client.post(cfg.endpoint, json=payload, headers=cfg.headers)
        if not resp.is_success:
            logger.warning("[v2.otel] OTLP export rejected status=%d", resp.status_code)
            return False
        return True
    except Exception:  # noqa: BLE001
        logger.warning("[v2.otel] OTLP export failed", exc_info=True)
        return False


def resolve_langfuse_score_config(env: Mapping[str, str] | None = None) -> OtlpConfig | None:
    """Resolve Langfuse Scores API endpoint when `LANGFUSE_PUBLIC_KEY` & `SECRET_KEY` are set."""
    use_fallback = env is None
    source = env if env is not None else os.environ
    pk = (
        source.get("LANGFUSE_PUBLIC_KEY")
        or (settings.langfuse_public_key if use_fallback else "")
    ).strip()
    sk = (
        source.get("LANGFUSE_SECRET_KEY")
        or (settings.langfuse_secret_key if use_fallback else "")
    ).strip()
    if not (pk and sk):
        return None
    host = _resolve_langfuse_host(source, use_settings_fallback=use_fallback)
    creds = base64.b64encode(f"{pk}:{sk}".encode()).decode("ascii")
    return OtlpConfig(
        endpoint=f"{host}/api/public/scores",
        headers={"Authorization": f"Basic {creds}", "Content-Type": "application/json"},
    )


def record_feedback_score(
    trace_id: str,
    name: str,
    value: float,
    *,
    comment: str = "",
    source: str = "support",
    base_dir: Path | None = None,
) -> Path | None:
    """Append a redacted user feedback score locally to `{trace_dir}/feedback_scores.jsonl`."""
    tid = trace_id.strip()[:64]
    metric = name.strip()[:64]
    if not tid or not metric:
        return None
    target = (base_dir or Path(settings.trace_dir)) / "feedback_scores.jsonl"
    row = {
        "ts": datetime.now(UTC).isoformat(timespec="seconds"),
        "trace_id": tid,
        "name": metric,
        "value": round(float(value), 4),
        "comment": redact_secrets(" ".join(comment.split()), profile="strict")[:240],
        "source": source.strip()[:32] or "support",
    }
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n")
        return target
    except OSError:
        return None


async def export_langfuse_score(
    trace_id: str,
    name: str,
    value: float,
    *,
    comment: str = "",
    source: str = "support",
    config: OtlpConfig | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
    request_timeout: float = 3.0,
    base_dir: Path | None = None,
) -> bool:
    """Record user feedback score locally and push to Langfuse Scores API when configured."""
    record_feedback_score(
        trace_id, name, value, comment=comment, source=source, base_dir=base_dir
    )
    cfg = config if config is not None else resolve_langfuse_score_config()
    if cfg is None:
        return False
    safe_comment = redact_secrets(" ".join(comment.split()), profile="strict")[:240]
    payload: dict[str, Any] = {
        "traceId": _normalize_trace_id(trace_id),
        "name": name.strip()[:64],
        "value": round(float(value), 4),
        "dataType": "NUMERIC",
    }
    if safe_comment:
        payload["comment"] = safe_comment
    try:
        if transport is not None:
            async with httpx.AsyncClient(
                timeout=httpx.Timeout(request_timeout),
                transport=transport,
                trust_env=False,
            ) as client:
                resp = await client.post(cfg.endpoint, json=payload, headers=cfg.headers)
        else:
            client = await _get_otlp_http_client(request_timeout)
            resp = await client.post(cfg.endpoint, json=payload, headers=cfg.headers)
        if not resp.is_success:
            logger.warning("[v2.otel] Langfuse score export rejected status=%d", resp.status_code)
            return False
        return True
    except Exception:  # noqa: BLE001
        logger.warning("[v2.otel] Langfuse score export failed", exc_info=True)
        return False


__all__ = [
    "OtlpConfig",
    "SpanContext",
    "TraceFlags",
    "build_otlp_payload",
    "close_otlp_http_client",
    "export_langfuse_score",
    "export_turn_otlp",
    "record_feedback_score",
    "resolve_langfuse_score_config",
    "resolve_otlp_config",
]
