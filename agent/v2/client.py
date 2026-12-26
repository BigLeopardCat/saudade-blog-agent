"""Async HTTP client for Rust `/api/v1/*` unified APIs with keep-alive pooling."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

import httpx
from langchain_core.runnables import RunnableConfig
from tenacity import AsyncRetrying, retry_if_exception_type, stop_after_attempt, wait_fixed

from agent.v2.state import resolve_delegation_token
from config.settings import settings

_TRANSIENT_GET_ERRORS = (httpx.ConnectError, httpx.RemoteProtocolError)
_GET_RETRY_DELAY_S = 0.15


@dataclass(frozen=True)
class ApiResult:
    ok: bool
    status: int
    data: Any = None
    meta: dict[str, Any] | None = None
    error_code: str = ""
    error_message: str = ""


def _host_base_url() -> str:
    admin_base = (settings.agent_admin_base or "").strip().rstrip("/")
    if admin_base:
        return admin_base
    internal = (settings.blog_internal_api_base or "").strip().rstrip("/")
    if internal:
        parts = urlsplit(internal)
        if parts.scheme and parts.netloc:
            return f"{parts.scheme}://{parts.netloc}"
        return internal
    return "http://127.0.0.1:3000"


def _auth_headers(
    config: RunnableConfig | None,
    *,
    idempotency_key: str | None = None,
) -> dict[str, str]:
    headers: dict[str, str] = {"Accept": "application/json"}
    token = resolve_delegation_token(config)
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if idempotency_key:
        headers["Idempotency-Key"] = idempotency_key
    return headers


class BlogV1Client:
    """Pooled async HTTP client over Rust `/api/v1/*` with explicit timeouts and safe GET retry."""

    def __init__(
        self,
        *,
        base_url: str | None = None,
        timeout: float = 10.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._base_url = (base_url or _host_base_url()).rstrip("/")
        self._timeout = float(timeout)
        self._transport = transport
        self._client: httpx.AsyncClient | None = None
        self._client_loop: asyncio.AbstractEventLoop | None = None

    def _get_client(self) -> httpx.AsyncClient:
        loop = asyncio.get_running_loop()
        if (
            self._client is None
            or self._client.is_closed
            or self._client_loop is not loop
        ):
            timeout_cfg = httpx.Timeout(
                connect=min(3.0, self._timeout),
                read=self._timeout,
                write=min(5.0, self._timeout),
                pool=min(5.0, self._timeout),
            )
            limits = httpx.Limits(
                max_connections=32,
                max_keepalive_connections=16,
                keepalive_expiry=30.0,
            )
            self._client = httpx.AsyncClient(
                timeout=timeout_cfg,
                limits=limits,
                transport=self._transport,
                trust_env=False,
            )
            self._client_loop = loop
        return self._client

    async def aclose(self) -> None:
        if self._client is not None and not self._client.is_closed:
            await self._client.aclose()
        self._client = None
        self._client_loop = None

    async def _send_with_safe_retry(
        self,
        method: str,
        url: str,
        *,
        params: dict[str, Any] | None,
        json_body: dict[str, Any] | None,
        headers: dict[str, str],
    ) -> httpx.Response:
        client = self._get_client()
        attempts = 2 if method.upper() == "GET" else 1
        async for attempt in AsyncRetrying(
            stop=stop_after_attempt(attempts),
            wait=wait_fixed(_GET_RETRY_DELAY_S),
            retry=retry_if_exception_type(_TRANSIENT_GET_ERRORS),
            reraise=True,
        ):
            with attempt:
                return await client.request(
                    method,
                    url,
                    params=params,
                    json=json_body,
                    headers=headers,
                )
        raise AssertionError("unreachable")  # pragma: no cover

    async def request(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        json_body: Mapping[str, Any] | None = None,
        config: RunnableConfig | None = None,
        idempotency_key: str | None = None,
    ) -> ApiResult:
        url = f"{self._base_url}{path}"
        headers = _auth_headers(config, idempotency_key=idempotency_key)
        clean_params = (
            {k: v for k, v in params.items() if v is not None and v != ""}
            if params
            else None
        )
        body = dict(json_body) if json_body is not None else None
        try:
            resp = await self._send_with_safe_retry(
                method,
                url,
                params=clean_params,
                json_body=body,
                headers=headers,
            )
        except httpx.TimeoutException:
            return ApiResult(
                ok=False,
                status=504,
                error_code="timeout",
                error_message="后端服务请求超时，请稍后重试。",
            )
        except httpx.HTTPError as exc:
            return ApiResult(
                ok=False,
                status=503,
                error_code="network_error",
                error_message=f"后端服务连接失败：{type(exc).__name__}",
            )

        return _parse_response(resp)

    async def get(
        self,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        config: RunnableConfig | None = None,
    ) -> ApiResult:
        return await self.request("GET", path, params=params, config=config)

    async def post(
        self,
        path: str,
        *,
        json_body: Mapping[str, Any] | None = None,
        config: RunnableConfig | None = None,
        idempotency_key: str | None = None,
    ) -> ApiResult:
        return await self.request(
            "POST",
            path,
            json_body=json_body,
            config=config,
            idempotency_key=idempotency_key,
        )

    async def post_multipart(
        self,
        path: str,
        *,
        files: Mapping[str, Any],
        data: Mapping[str, Any] | None = None,
        config: RunnableConfig | None = None,
    ) -> ApiResult:
        url = f"{self._base_url}{path}"
        headers = _auth_headers(config)
        form_data = {k: str(v) for k, v in data.items() if v is not None} if data else None
        try:
            client = self._get_client()
            resp = await client.post(
                url,
                files=dict(files),
                data=form_data,
                headers=headers,
            )
        except httpx.TimeoutException:
            return ApiResult(
                ok=False,
                status=504,
                error_code="timeout",
                error_message="图片上传超时，请稍后重试。",
            )
        except httpx.HTTPError as exc:
            return ApiResult(
                ok=False,
                status=503,
                error_code="network_error",
                error_message=f"后端服务连接失败：{type(exc).__name__}",
            )
        return _parse_response(resp)

    async def patch(
        self,
        path: str,
        *,
        json_body: Mapping[str, Any] | None = None,
        config: RunnableConfig | None = None,
        idempotency_key: str | None = None,
    ) -> ApiResult:
        return await self.request(
            "PATCH",
            path,
            json_body=json_body,
            config=config,
            idempotency_key=idempotency_key,
        )

    async def delete(
        self,
        path: str,
        *,
        json_body: Mapping[str, Any] | None = None,
        config: RunnableConfig | None = None,
        idempotency_key: str | None = None,
    ) -> ApiResult:
        return await self.request(
            "DELETE",
            path,
            json_body=json_body,
            config=config,
            idempotency_key=idempotency_key,
        )


def _parse_response(resp: httpx.Response) -> ApiResult:
    try:
        payload = resp.json()
    except ValueError:
        return ApiResult(
            ok=False,
            status=resp.status_code,
            error_code="invalid_json",
            error_message=f"后端返回非 JSON 响应（HTTP {resp.status_code}）。",
        )
    if resp.is_success and isinstance(payload, dict) and "data" in payload:
        legacy_code = payload.get("code")
        if isinstance(legacy_code, int) and legacy_code >= 400:
            return ApiResult(
                ok=False,
                status=legacy_code,
                error_code="api_error",
                error_message=str(
                    payload.get("message") or f"请求失败（code={legacy_code}）"
                ),
            )
        meta = payload.get("meta")
        return ApiResult(
            ok=True,
            status=resp.status_code,
            data=payload["data"],
            meta=meta if isinstance(meta, dict) else None,
        )
    if (
        isinstance(payload, dict)
        and isinstance(payload.get("message"), str)
        and not resp.is_success
    ):
        return ApiResult(
            ok=False,
            status=resp.status_code,
            error_code="api_error",
            error_message=str(payload["message"]),
        )
    err_obj = payload.get("error") if isinstance(payload, dict) else None
    if isinstance(err_obj, dict):
        return ApiResult(
            ok=False,
            status=resp.status_code,
            error_code=str(err_obj.get("code") or "api_error"),
            error_message=str(err_obj.get("message") or f"请求失败（HTTP {resp.status_code}）"),
        )
    return ApiResult(
        ok=False,
        status=resp.status_code,
        error_code="api_error",
        error_message=f"请求失败（HTTP {resp.status_code}）。",
    )
