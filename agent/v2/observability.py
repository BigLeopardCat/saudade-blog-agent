"""OpenTelemetry GenAI semantic conventions & OTLP/HTTP exporter for Langfuse (ADR-0041 S5).

Zero-dependency OTLP/HTTP JSON emitter targeting self-hosted Langfuse
(`/api/public/otel/v1/traces` with Basic auth) or any generic OTLP collector
(`OTEL_EXPORTER_OTLP_ENDPOINT`), while JSONL traces remain active as fallback.
"""

from __future__ import annotations

import base64
import logging
import os
import time
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

import httpx

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class OtlpConfig:
    """Resolved OTLP/HTTP destination and auth headers."""

    endpoint: str
    headers: dict[str, str]
    service_name: str = "saudade-blog-agent"


def resolve_otlp_config(env: Mapping[str, str] | None = None) -> OtlpConfig | None:
    """Resolve Langfuse OTLP endpoint first, then generic `OTEL_EXPORTER_OTLP_ENDPOINT`."""
    source = env if env is not None else os.environ
    pk = (source.get("LANGFUSE_PUBLIC_KEY") or "").strip()
    sk = (source.get("LANGFUSE_SECRET_KEY") or "").strip()
    if pk and sk:
        host = (source.get("LANGFUSE_HOST") or "http://127.0.0.1:3001").strip().rstrip("/")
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


def _otel_attr(key: str, val: Any) -> dict[str, Any]:
    if isinstance(val, bool):
        return {"key": key, "value": {"boolValue": val}}
    if isinstance(val, int):
        return {"key": key, "value": {"intValue": str(val)}}
    if isinstance(val, float):
        return {"key": key, "value": {"doubleValue": val}}
    return {"key": key, "value": {"stringValue": str(val)}}


def _make_span(
    *,
    trace_id: str,
    span_id: str,
    parent_span_id: str | None,
    name: str,
    start_ns: int,
    end_ns: int,
    attributes: Mapping[str, Any],
    status_error: str | None = None,
) -> dict[str, Any]:
    span: dict[str, Any] = {
        "traceId": trace_id,
        "spanId": span_id,
        "name": name,
        "kind": 1,  # SPAN_KIND_INTERNAL
        "startTimeUnixNano": str(start_ns),
        "endTimeUnixNano": str(max(start_ns, end_ns)),
        "attributes": [_otel_attr(k, v) for k, v in attributes.items() if v is not None],
        "status": {"code": 2, "message": status_error} if status_error else {"code": 1},
    }
    if parent_span_id:
        span["parentSpanId"] = parent_span_id
    return span


def build_otlp_payload(
    record: Mapping[str, Any],
    *,
    service_name: str = "saudade-blog-agent",
    now_ns: int | None = None,
) -> dict[str, Any]:
    """Convert a v2 `TurnTrace` record into an OTLP/HTTP `resourceSpans` payload."""
    end_ns = now_ns if now_ns is not None else time.time_ns()
    duration_ms = max(1, int(record.get("duration_ms") or 1))
    start_ns = end_ns - duration_ms * 1_000_000

    raw_tid = str(record.get("trace_id") or "")
    trace_id = (raw_tid + uuid.uuid4().hex)[:32].ljust(32, "0")
    root_span_id = uuid.uuid4().hex[:16]

    error_msg = str(record.get("error") or "") or None
    root_attrs: dict[str, Any] = {
        "gen_ai.operation.name": "agent.run",
        "gen_ai.request.model": str(record.get("model") or ""),
        "gen_ai.usage.input_tokens": int(record.get("input_tokens") or 0),
        "gen_ai.usage.output_tokens": int(record.get("output_tokens") or 0),
        "gen_ai.usage.cache_read_input_tokens": int(record.get("cache_read_tokens") or 0),
        "saudade.thread_id": str(record.get("thread_id") or ""),
        "saudade.role": str(record.get("role") or ""),
        "saudade.kind": str(record.get("kind") or "stream"),
        "saudade.status": str(record.get("status") or "ok"),
        "saudade.rounds": int(record.get("rounds") or 0),
        "saudade.ttft_ms": record.get("ttft_ms"),
        "saudade.redaction.count": int(record.get("redaction_count") or 0),
    }
    redaction_rules = record.get("redaction_rules")
    if isinstance(redaction_rules, list) and redaction_rules:
        root_attrs["saudade.redaction.rules"] = ",".join(str(r) for r in redaction_rules)
    spans: list[dict[str, Any]] = [
        _make_span(
            trace_id=trace_id,
            span_id=root_span_id,
            parent_span_id=None,
            name="agent.run",
            start_ns=start_ns,
            end_ns=end_ns,
            attributes=root_attrs,
            status_error=error_msg,
        )
    ]

    rounds = max(0, int(record.get("rounds") or 0))
    if rounds > 0:
        spans.append(
            _make_span(
                trace_id=trace_id,
                span_id=uuid.uuid4().hex[:16],
                parent_span_id=root_span_id,
                name="gen_ai.chat",
                start_ns=start_ns,
                end_ns=end_ns,
                attributes={
                    "gen_ai.operation.name": "chat",
                    "gen_ai.request.model": str(record.get("model") or ""),
                    "gen_ai.usage.input_tokens": int(record.get("input_tokens") or 0),
                    "gen_ai.usage.output_tokens": int(record.get("output_tokens") or 0),
                    "gen_ai.usage.cache_read_input_tokens": int(
                        record.get("cache_read_tokens") or 0
                    ),
                    "saudade.rounds": rounds,
                },
                status_error=error_msg,
            )
        )

    for call in record.get("tool_calls") or []:
        if not isinstance(call, Mapping):
            continue
        t_status = str(call.get("status") or "success")
        t_err = t_status if t_status in {"error", "rejected"} else None
        spans.append(
            _make_span(
                trace_id=trace_id,
                span_id=uuid.uuid4().hex[:16],
                parent_span_id=root_span_id,
                name=f"gen_ai.execute_tool:{call.get('name', 'unknown')}",
                start_ns=start_ns,
                end_ns=end_ns,
                attributes={
                    "gen_ai.operation.name": "execute_tool",
                    "gen_ai.tool.name": str(call.get("name") or ""),
                    "gen_ai.tool.call.id": str(call.get("call_id") or ""),
                    "saudade.tool.status": t_status,
                },
                status_error=t_err,
            )
        )

    return {
        "resourceSpans": [
            {
                "resource": {
                    "attributes": [
                        _otel_attr("service.name", service_name),
                        _otel_attr("saudade.git_sha", str(record.get("sha") or "")),
                    ]
                },
                "scopeSpans": [
                    {
                        "scope": {"name": "saudade.agent.v2", "version": "2.1"},
                        "spans": spans,
                    }
                ],
            }
        ]
    }


async def export_turn_otlp(
    record: Mapping[str, Any],
    *,
    config: OtlpConfig | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
    request_timeout: float = 3.0,
) -> bool:
    """Best-effort async OTLP/HTTP export; silently returns False when unconfigured."""
    cfg = config if config is not None else resolve_otlp_config()
    if cfg is None:
        return False
    payload = build_otlp_payload(record, service_name=cfg.service_name)
    try:
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(request_timeout),
            transport=transport,
            trust_env=False,
        ) as client:
            resp = await client.post(cfg.endpoint, json=payload, headers=cfg.headers)
        if not resp.is_success:
            logger.debug("[v2.otel] OTLP export rejected status=%d", resp.status_code)
            return False
        return True
    except Exception:  # noqa: BLE001
        logger.debug("[v2.otel] OTLP export failed", exc_info=True)
        return False
