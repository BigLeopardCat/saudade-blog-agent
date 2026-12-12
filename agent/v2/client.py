"""Async HTTP client for Rust `/api/v1/*` unified APIs."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

import httpx
from langchain_core.runnables import RunnableConfig

from config.settings import settings


@dataclass(frozen=True)
class ApiResult:
    ok: bool
    status: int
    data: Any = None
    meta: dict[str, Any] | None = None
    error_code: str = ""
    error_message: str = ""


def _host_base_url() -> str:
    raw = settings.blog_internal_api_base or settings.agent_admin_base or "http://127.0.0.1:3000"
    return raw.strip().rstrip("/")


def _auth_headers(
    config: RunnableConfig | None,
    *,
    idempotency_key: str | None = None,
) -> dict[str, str]:
    headers: dict[str, str] = {"Accept": "application/json"}
    configurable = (config or {}).get("configurable") or {}
    token = configurable.get("delegation_token")
    if isinstance(token, str) and token.strip():
        headers["Authorization"] = f"Bearer {token.strip()}"
    if idempotency_key:
        headers["Idempotency-Key"] = idempotency_key
    return headers


class BlogV1Client:
    """Thin, stateless-friendly async wrapper over Rust `/api/v1/*`."""

    def __init__(
        self,
        *,
        base_url: str | None = None,
        timeout: float = 10.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._base_url = (base_url or _host_base_url()).rstrip("/")
        self._timeout = timeout
        self._transport = transport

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
        try:
            async with httpx.AsyncClient(
                timeout=self._timeout,
                transport=self._transport,
            ) as client:
                resp = await client.request(
                    method,
                    url,
                    params=clean_params,
                    json=dict(json_body) if json_body is not None else None,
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
        meta = payload.get("meta")
        return ApiResult(
            ok=True,
            status=resp.status_code,
            data=payload["data"],
            meta=meta if isinstance(meta, dict) else None,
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
