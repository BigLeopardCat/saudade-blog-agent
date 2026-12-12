# -*- coding: utf-8 -*-
"""Shared read-only HTTP channel helpers retained for Hybrid RAG corpus sync."""

from __future__ import annotations

import logging
import re

import httpx

from config import settings as _settings
from tools.http_channel import (
    API_RESPONSE_BYTES,
    ERROR_INVALID_RESPONSE,
    READ_ATTEMPTS,
    READ_TIMEOUT,
    Failure,
    read_failure,
    request_json,
)
from tools.result import ToolResult

logger = logging.getLogger(__name__)

API_BASE = _settings.blog_internal_api_base or _settings.blog_api_base


def _site_base(api_base: str) -> str:
    match = re.match(r"^(https?://[^/]+)", api_base or "")
    return match.group(1).rstrip("/") if match else ""


SITE_BASE = _site_base(_settings.blog_api_base)
_client = httpx.Client(timeout=15)


def _request_timeout() -> float:
    return float(READ_TIMEOUT)


def _get(
    path: str,
    *,
    not_found_text: str = "",
    payload: dict | None = None,
    max_response_bytes: int = API_RESPONSE_BYTES,
) -> dict | list | ToolResult:
    """Read a public API envelope without turning failures into empty results."""
    body, failure = request_json(
        _client,
        method="POST" if payload is not None else "GET",
        url=f"{API_BASE}{path}",
        json_body=payload,
        timeout=_request_timeout,
        attempts=READ_ATTEMPTS,
        max_response_bytes=max_response_bytes,
    )
    if failure is not None:
        return read_failure(
            failure,
            deny_msg="当前身份无权读取该公开数据",
            not_found_text=not_found_text,
        )
    assert body is not None
    if "data" not in body:
        return read_failure(
            Failure(ERROR_INVALID_RESPONSE),
            deny_msg="当前身份无权读取该公开数据",
            not_found_text=not_found_text,
        )
    return body["data"]
