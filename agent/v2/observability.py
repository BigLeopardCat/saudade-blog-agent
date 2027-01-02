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
from collections import Counter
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
    if isinstance(val, list | tuple):
        return {
            "key": key,
            "value": {
                "arrayValue": {
                    "values": [{"stringValue": str(item)} for item in val if item is not None]
                }
            },
        }
    return {"key": key, "value": {"stringValue": str(val)}}


def _iso_from_ns(ns: int) -> str:
    return (
        datetime.fromtimestamp(ns / 1_000_000_000.0, tz=UTC)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


def _resolve_environment() -> str:
    return (
        os.getenv("LANGFUSE_ENVIRONMENT")
        or os.getenv("SAUDADE_ENV")
        or "production"
    ).strip() or "production"


def _build_trace_tags(record: Mapping[str, Any]) -> list[str]:
    tags: list[str] = []
    role = str(record.get("role") or "").strip()
    if role:
        tags.append(f"role:{role}")
    status = str(record.get("status") or "ok").strip()
    if status:
        tags.append(f"status:{status}")
    kind = str(record.get("kind") or "stream").strip()
    if kind:
        tags.append(f"kind:{kind}")
    tcs = [c for c in (record.get("tool_calls") or []) if isinstance(c, Mapping)]
    if tcs:
        tags.append("tools")
        counts = Counter(str(c.get("name") or "") for c in tcs if c.get("name"))
        if any(cnt >= 3 for cnt in counts.values()):
            tags.append("repeat_tools")
    if record.get("hitl_tools") or status == "interrupted":
        tags.append("hitl")
    return tags


def _common_langfuse_attrs(
    record: Mapping[str, Any],
    *,
    env_name: str,
    version_str: str,
) -> dict[str, Any]:
    attrs: dict[str, Any] = {
        "langfuse.environment": env_name,
        "langfuse.version": version_str,
    }
    thread_id = str(record.get("thread_id") or "")
    uid = record.get("uid")
    if thread_id:
        attrs["session.id"] = thread_id
        attrs["langfuse.session.id"] = thread_id
    if uid is not None and str(uid) != "":
        attrs["user.id"] = str(uid)
        attrs["langfuse.user.id"] = str(uid)
    return attrs


def _build_model_parameters(record: Mapping[str, Any]) -> str:
    params: dict[str, Any] = {}
    temp = record.get("temperature")
    if isinstance(temp, int | float) and not isinstance(temp, bool):
        params["temperature"] = float(temp)
    max_tok = record.get("max_tokens")
    if isinstance(max_tok, int) and not isinstance(max_tok, bool) and max_tok > 0:
        params["max_tokens"] = max_tok
    provider = str(record.get("provider") or settings.llm_provider or "").strip()
    if provider:
        params["provider"] = provider
    return json.dumps(params, ensure_ascii=False, sort_keys=True)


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


def _build_generation_attrs(
    record: Mapping[str, Any],
    *,
    model_name: str,
    input_tokens: int,
    output_tokens: int,
    cache_read_tokens: int,
    cost_usd: Any,
    rounds_count: int,
    input_text: str,
    output_text: str,
    completion_start_ns: int | None,
    common_attrs: Mapping[str, Any],
    error_msg: str | None,
) -> dict[str, Any]:
    provider = str(record.get("provider") or settings.llm_provider or "").strip()
    attrs: dict[str, Any] = {
        **common_attrs,
        "langfuse.observation.type": "generation",
        "langfuse.observation.level": "ERROR" if error_msg else "DEFAULT",
        "gen_ai.operation.name": "chat",
        "gen_ai.request.model": model_name,
        "gen_ai.response.model": model_name,
        "langfuse.observation.model.name": model_name,
        "langfuse.observation.model.parameters": _build_model_parameters(record),
        "gen_ai.usage.input_tokens": input_tokens,
        "gen_ai.usage.output_tokens": output_tokens,
        "gen_ai.usage.cache_read_input_tokens": cache_read_tokens,
        "saudade.rounds": rounds_count,
    }
    if provider:
        attrs["gen_ai.system"] = provider
        attrs["gen_ai.provider.name"] = provider
    if input_text:
        attrs["langfuse.observation.input"] = input_text
    if output_text:
        attrs["langfuse.observation.output"] = output_text
    if completion_start_ns is not None:
        attrs["langfuse.observation.completion_start_time"] = _iso_from_ns(completion_start_ns)
    if isinstance(cost_usd, int | float) and not isinstance(cost_usd, bool) and cost_usd >= 0:
        attrs["gen_ai.usage.cost"] = float(cost_usd)
        attrs["langfuse.observation.cost_details"] = json.dumps({"total": float(cost_usd)})
    return attrs


def _emit_generation_spans(
    tracer: Any,
    root_ctx: Any,
    record: Mapping[str, Any],
    *,
    tool_windows: list[tuple[Mapping[str, Any], int, int]],
    start_ns: int,
    end_ns: int,
    common_attrs: Mapping[str, Any],
    error_msg: str | None,
) -> None:
    raw_rounds = [r for r in (record.get("llm_rounds") or []) if isinstance(r, Mapping)]
    msg_preview = str(record.get("message_preview") or "")
    reply_preview = str(record.get("reply_preview") or "")
    fallback_model = str(record.get("model") or "")

    if raw_rounds:
        multi = len(raw_rounds) > 1
        for idx, rnd in enumerate(raw_rounds):
            r_no = int(rnd.get("round") or (idx + 1))
            r_start = min(end_ns, start_ns + max(0, int(rnd.get("started_ms") or 0)) * 1_000_000)
            r_end_raw = start_ns + max(0, int(rnd.get("ended_ms") or 0)) * 1_000_000
            r_end = min(end_ns, max(r_start + 1_000_000, r_end_raw))
            r_ttft = rnd.get("ttft_ms")
            comp_ns = (
                min(r_end, r_start + int(r_ttft) * 1_000_000)
                if isinstance(r_ttft, int | float) and r_ttft >= 0
                else None
            )
            is_last = idx == len(raw_rounds) - 1
            r_in_text = (
                msg_preview if idx == 0 else f"[round {r_no} continuation after tool results]"
            )
            r_out_text = (
                str(rnd.get("output_preview") or "")
                or (reply_preview if is_last else "")
            )
            r_err = error_msg if is_last else None
            attrs = _build_generation_attrs(
                record,
                model_name=str(rnd.get("model") or fallback_model),
                input_tokens=int(rnd.get("input_tokens") or 0),
                output_tokens=int(rnd.get("output_tokens") or 0),
                cache_read_tokens=int(rnd.get("cache_read_tokens") or 0),
                cost_usd=rnd.get("cost_usd"),
                rounds_count=len(raw_rounds),
                input_text=r_in_text,
                output_text=r_out_text,
                completion_start_ns=comp_ns,
                common_attrs=common_attrs,
                error_msg=r_err,
            )
            span_name = f"gen_ai.chat#{r_no}" if multi else "gen_ai.chat"
            span = tracer.start_span(
                span_name,
                context=root_ctx,
                kind=SpanKind.INTERNAL,
                attributes=attrs,
                start_time=r_start,
            )
            span.set_status(Status(StatusCode.ERROR, r_err) if r_err else Status(StatusCode.OK))
            span.end(end_time=r_end)
        return

    rounds = max(0, int(record.get("rounds") or 0))
    if rounds <= 0:
        return
    total_tool_ns = sum(max(0, c_end - c_start) for _, c_start, c_end in tool_windows)
    chat_end_ns = max(start_ns + 1_000_000, end_ns - total_tool_ns)
    raw_ttft = record.get("ttft_ms")
    comp_ns = (
        min(chat_end_ns, start_ns + int(raw_ttft) * 1_000_000)
        if isinstance(raw_ttft, int | float) and raw_ttft >= 0
        else None
    )
    attrs = _build_generation_attrs(
        record,
        model_name=fallback_model,
        input_tokens=int(record.get("input_tokens") or 0),
        output_tokens=int(record.get("output_tokens") or 0),
        cache_read_tokens=int(record.get("cache_read_tokens") or 0),
        cost_usd=record.get("provider_cost_usd"),
        rounds_count=rounds,
        input_text=msg_preview,
        output_text=reply_preview,
        completion_start_ns=comp_ns,
        common_attrs=common_attrs,
        error_msg=error_msg,
    )
    chat_span = tracer.start_span(
        "gen_ai.chat",
        context=root_ctx,
        kind=SpanKind.INTERNAL,
        attributes=attrs,
        start_time=start_ns,
    )
    chat_span.set_status(
        Status(StatusCode.ERROR, error_msg) if error_msg else Status(StatusCode.OK)
    )
    chat_span.end(end_time=chat_end_ns)


def _emit_child_spans(
    tracer: Any,
    root_ctx: Any,
    record: Mapping[str, Any],
    *,
    start_ns: int,
    end_ns: int,
    common_attrs: Mapping[str, Any],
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

    _emit_generation_spans(
        tracer,
        root_ctx,
        record,
        tool_windows=tool_windows,
        start_ns=start_ns,
        end_ns=end_ns,
        common_attrs=common_attrs,
        error_msg=error_msg,
    )

    for call, c_start, c_end in tool_windows:
        t_status = str(call.get("status") or "success")
        t_err = t_status if t_status in {"error", "rejected"} else None
        arg_keys = call.get("arg_keys")
        args_preview = str(call.get("args_preview") or "").strip()
        if not args_preview and isinstance(arg_keys, list) and arg_keys:
            args_preview = json.dumps({"arg_keys": [str(k) for k in arg_keys[:12]]})
        output_preview = str(call.get("output_preview") or "").strip() or f"status={t_status}"
        tool_attrs: dict[str, Any] = {
            **common_attrs,
            "langfuse.observation.type": "tool",
            "langfuse.observation.level": "ERROR" if t_err else "DEFAULT",
            "gen_ai.operation.name": "execute_tool",
            "gen_ai.tool.name": str(call.get("name") or ""),
            "gen_ai.tool.call.id": str(call.get("call_id") or ""),
            "saudade.tool.status": t_status,
            "langfuse.observation.output": output_preview,
        }
        if args_preview:
            tool_attrs["langfuse.observation.input"] = args_preview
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


def _build_root_attrs(
    record: Mapping[str, Any],
    *,
    common_attrs: Mapping[str, Any],
    version_str: str,
    error_msg: str | None,
) -> dict[str, Any]:
    rounds = max(0, int(record.get("rounds") or 0))
    root_attrs: dict[str, Any] = {
        **common_attrs,
        "langfuse.observation.type": "agent",
        "langfuse.observation.level": "ERROR" if error_msg else "DEFAULT",
        "langfuse.release": version_str,
        "gen_ai.operation.name": "agent.run",
        "saudade.model": str(record.get("model") or ""),
        "saudade.thread_id": str(record.get("thread_id") or ""),
        "saudade.role": str(record.get("role") or ""),
        "saudade.kind": str(record.get("kind") or "stream"),
        "saudade.status": str(record.get("status") or "ok"),
        "saudade.rounds": rounds,
        "saudade.redaction.count": int(record.get("redaction_count") or 0),
    }
    tags = _build_trace_tags(record)
    if tags:
        root_attrs["langfuse.trace.tags"] = tags
    msg_preview = str(record.get("message_preview") or "")
    if msg_preview:
        root_attrs["langfuse.trace.input"] = msg_preview
        root_attrs["langfuse.observation.input"] = msg_preview
    reply_preview = str(record.get("reply_preview") or "")
    root_out = reply_preview or (f"[error] {error_msg}" if error_msg else "")
    if root_out:
        root_attrs["langfuse.trace.output"] = root_out
        root_attrs["langfuse.observation.output"] = root_out
    if rounds == 0 and not record.get("llm_rounds"):
        model_str = str(record.get("model") or "")
        root_attrs["gen_ai.request.model"] = model_str
        root_attrs["langfuse.observation.model.name"] = model_str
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
    return root_attrs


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

    env_name = _resolve_environment()
    sha_short = str(record.get("sha") or "").strip()[:12]
    app_ver = get_version()
    version_str = f"{app_ver}@{sha_short}" if sha_short else app_ver

    collector = _CollectorExporter()
    resource = Resource.create(
        {
            "service.name": service_name,
            "service.version": version_str,
            "deployment.environment.name": env_name,
            "saudade.git_sha": sha_short,
        }
    )
    provider = TracerProvider(resource=resource)
    provider.add_span_processor(SimpleSpanProcessor(collector))
    tracer = provider.get_tracer("saudade.agent", app_ver)

    common_attrs = _common_langfuse_attrs(record, env_name=env_name, version_str=version_str)
    root_attrs = _build_root_attrs(
        record, common_attrs=common_attrs, version_str=version_str, error_msg=error_msg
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
        tracer,
        root_ctx,
        record,
        start_ns=start_ns,
        end_ns=end_ns,
        common_attrs=common_attrs,
        error_msg=error_msg,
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
