#!/usr/bin/env python3
"""Model Context Protocol (MCP) Server for comprehensive Saudade Blog management.

Exposes pure-API blog administration tools (articles, talks, moderation, gallery,
AI image generation, announcements, taxonomy, todos, accounts, diagnostics) over
standard MCP JSON-RPC 2.0 (Streamable HTTP via FastAPI `/mcp` or local/SSH `stdio`).

Security invariants:
- Strictly API-only: calls Rust `/api/v1/*` and `/api/protect/image-generation/*`;
  never exposes shell execution, filesystem writes, or deployment actions.
- Short-lived `Scope::Tools` delegation tokens are minted on demand via HMAC-signed
  Rust `/api/v1/internal/mcp/mint-delegation`, keeping `BLOG_DELEGATION_SECRET` and
  `JWT_SECRET` exclusively inside the Rust host.
- Every tool carries MCP `annotations` (`readOnlyHint`, `destructiveHint`,
  `idempotentHint`, `openWorldHint`) so clients like Gemini CLI can confirm high-impact ops.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
import time
import uuid
from collections.abc import Callable, Sequence
from typing import Any

import httpx
from langchain_core.runnables import RunnableConfig
from langchain_core.tools import BaseTool
from pydantic import BaseModel

from agent.v2.client import BlogV1Client, _host_base_url
from agent.v2.persistence import default_semantic_search
from agent.v2.registry import ToolRegistry
from agent.v2.runs.settler import sign_internal_body
from agent.v2.state import RiskTier, Role
from agent.v2.tools.catalog import build_tool_registry
from config.settings import settings

logger = logging.getLogger(__name__)

SUPPORTED_PROTOCOLS = ("2025-03-26", "2024-11-05")
DEFAULT_PROTOCOL = "2025-03-26"
SERVER_INFO = {"name": "saudade-mcp-blog", "version": "2.1.0"}

# Browser-only or personal-user tools omitted from the Blog Management MCP surface.
_EXCLUDED_TOOLS = frozenset({
    "page_action",
    "my_action",
    "my_support",
    "my_delete_notifications",
})

_DESTRUCTIVE_TOOLS = frozenset({
    "admin_delete_records",
    "admin_sanction_account",
    "cancel_schedule",
})

_OPEN_WORLD_TOOLS = frozenset({"generate_image"})


def _rpc_err(req_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}


def _tool_input_schema(tool: BaseTool) -> dict[str, Any]:
    schema_cls = getattr(tool, "args_schema", None)
    if isinstance(schema_cls, type) and issubclass(schema_cls, BaseModel):
        raw = schema_cls.model_json_schema()
        props = dict(raw.get("properties") or {})
        props.pop("config", None)
        required = [r for r in (raw.get("required") or []) if r != "config"]
        result: dict[str, Any] = {
            "type": "object",
            "properties": props,
            "additionalProperties": False,
        }
        if required:
            result["required"] = required
        if "$defs" in raw:
            result["$defs"] = raw["$defs"]
        return result
    return {"type": "object", "properties": {}, "additionalProperties": True}


def _tool_annotations(name: str, risk: RiskTier) -> dict[str, bool]:
    is_read = risk is RiskTier.TIER_0_READ
    is_destructive = name in _DESTRUCTIVE_TOOLS
    return {
        "readOnlyHint": is_read,
        "destructiveHint": is_destructive,
        "idempotentHint": is_read,
        "openWorldHint": name in _OPEN_WORLD_TOOLS,
    }


class DelegationTokenProvider:
    """Fetches & caches short-lived (300s) `Scope::Tools` delegation tokens from Rust."""

    def __init__(
        self,
        *,
        admin_uid: int | None = None,
        base_url: str | None = None,
        secret: str | None = None,
        static_token: str | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._admin_uid = admin_uid if admin_uid is not None else settings.mcp_blog_admin_uid
        self._base_url = (base_url or _host_base_url()).rstrip("/")
        self._secret = secret
        self._static_token = (static_token or "").strip()
        self._transport = transport
        self._cached_token = ""
        self._expires_at = 0.0
        self._lock = asyncio.Lock()

    @property
    def admin_uid(self) -> int:
        return self._admin_uid

    async def get_token(self) -> str:
        if self._static_token:
            return self._static_token
        now = time.monotonic()
        if self._cached_token and now < self._expires_at - 60.0:
            return self._cached_token
        async with self._lock:
            now = time.monotonic()
            if self._cached_token and now < self._expires_at - 60.0:
                return self._cached_token
            token, ttl = await self._mint_from_rust()
            self._cached_token = token
            self._expires_at = time.monotonic() + max(60.0, float(ttl))
            return token

    async def _mint_from_rust(self) -> tuple[str, int]:
        secret = (
            self._secret
            if self._secret is not None
            else (
                os.environ.get("RAG_WEBHOOK_SECRET", "").strip()
                or settings.agent_assertion_secret.strip()
            )
        )
        if not secret:
            raise RuntimeError("AGENT_ASSERTION_SECRET 未配置，无法签发后台委托令牌。")
        body = json.dumps(
            {"uid": self._admin_uid}, ensure_ascii=False, separators=(",", ":")
        ).encode("utf-8")
        signature = sign_internal_body(body, secret=secret)
        url = f"{self._base_url}/api/v1/internal/mcp/mint-delegation"
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(5.0),
            transport=self._transport,
            trust_env=False,
        ) as client:
            resp = await client.post(
                url,
                content=body,
                headers={
                    "Content-Type": "application/json",
                    "X-Internal-Signature": signature,
                },
            )
        if not resp.is_success:
            raise RuntimeError(f"Rust 签发后台委托令牌失败（HTTP {resp.status_code}）。")
        payload = resp.json()
        data = payload.get("data") if isinstance(payload, dict) else None
        token = str(data.get("token") or "").strip() if isinstance(data, dict) else ""
        if not token:
            raise RuntimeError("Rust 返回的委托令牌为空。")
        ttl = int(data.get("expires_in") or 300) if isinstance(data, dict) else 300
        return token, ttl


class BlogMcpServer:
    """Async MCP JSON-RPC 2.0 handler exposing pure-API blog administration tools."""

    def __init__(
        self,
        *,
        client: BlogV1Client | None = None,
        token_provider: DelegationTokenProvider | None = None,
        allow_destructive: bool | None = None,
        semantic_search: Callable[[str, int], list[dict[str, Any]]] | None = None,
        extra_tools: Sequence[BaseTool] = (),
    ) -> None:
        self._client = client or BlogV1Client(timeout=30.0)
        self._owns_client = client is None
        self._token_provider = token_provider or DelegationTokenProvider()
        self._allow_destructive = (
            settings.mcp_blog_allow_destructive
            if allow_destructive is None
            else bool(allow_destructive)
        )
        self._registry: ToolRegistry = build_tool_registry(
            role=Role.ADMIN,
            client=self._client,
            semantic_search=semantic_search or default_semantic_search,
            extra_tools=extra_tools,
        )
        self._tools: dict[str, BaseTool] = {}
        self._descriptors: list[dict[str, Any]] = []
        for tool in self._registry.tools_for_role(Role.ADMIN):
            if tool.name in _EXCLUDED_TOOLS:
                continue
            if not self._allow_destructive and tool.name in _DESTRUCTIVE_TOOLS:
                continue
            spec = self._registry.spec_for(tool.name)
            risk = spec.risk if spec is not None else RiskTier.TIER_2_HIGH_WRITE
            self._tools[tool.name] = tool
            self._descriptors.append(
                {
                    "name": tool.name,
                    "description": tool.description,
                    "inputSchema": _tool_input_schema(tool),
                    "annotations": _tool_annotations(tool.name, risk),
                }
            )

    @property
    def tool_names(self) -> list[str]:
        return [d["name"] for d in self._descriptors]

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    def _negotiate_protocol(self, params: dict[str, Any]) -> str:
        requested = str(params.get("protocolVersion") or "").strip()
        if requested in SUPPORTED_PROTOCOLS:
            return requested
        return DEFAULT_PROTOCOL

    async def _call_tool(self, req_id: Any, params: dict[str, Any]) -> dict[str, Any]:
        name = str(params.get("name") or "").strip()
        tool = self._tools.get(name)
        if tool is None:
            return _rpc_err(req_id, -32601, f"Unknown or disabled blog tool: {name}")
        raw_args = params.get("arguments")
        if raw_args is not None and not isinstance(raw_args, dict):
            return _rpc_err(req_id, -32602, "Tool arguments must be a JSON object")
        args: dict[str, Any] = dict(raw_args) if isinstance(raw_args, dict) else {}

        t0 = time.perf_counter()
        try:
            delegation_token = await self._token_provider.get_token()
            uid = self._token_provider.admin_uid
            config: RunnableConfig = {
                "configurable": {
                    "delegation_token": delegation_token,
                    "uid": uid,
                    "role": Role.ADMIN.value,
                    "thread_id": f"mcp:u{uid}",
                    "tool_call_id": f"mcp_{uuid.uuid4().hex[:16]}",
                }
            }
            output = await tool.ainvoke(args, config=config)
            text = output if isinstance(output, str) else json.dumps(output, ensure_ascii=False)
            elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
            logger.info(
                "[mcp.blog] tool=%s uid=%d ok=true elapsed_ms=%.1f",
                name,
                uid,
                elapsed_ms,
            )
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {"content": [{"type": "text", "text": text}], "isError": False},
            }
        except Exception as exc:  # noqa: BLE001
            elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
            logger.warning(
                "[mcp.blog] tool=%s ok=false elapsed_ms=%.1f error=%s",
                name,
                elapsed_ms,
                type(exc).__name__,
            )
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": f"工具执行失败：{exc}"}],
                    "isError": True,
                },
            }

    async def handle_rpc(self, request: dict[str, Any]) -> dict[str, Any] | None:
        """Process a single MCP JSON-RPC 2.0 message; return None for notifications."""
        req_id = request.get("id")
        method = str(request.get("method") or "")
        raw_params = request.get("params")
        params: dict[str, Any] = raw_params if isinstance(raw_params, dict) else {}

        if method.startswith("notifications/"):
            return None
        if method == "ping":
            return {"jsonrpc": "2.0", "id": req_id, "result": {}}
        if method == "initialize":
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": self._negotiate_protocol(params),
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": SERVER_INFO,
                    "instructions": (
                        "Saudade Blog 全面管理 MCP 服务（纯 API 模式）。"
                        "支持文章创作/编辑/发布、说说管理、评论与河灯审核、客服工单与额度审批、"
                        "图库与封面、AI 生图、公告、待办、分类标签与站点诊断。"
                    ),
                },
            }
        if method == "tools/list":
            return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": self._descriptors}}
        if method == "tools/call":
            return await self._call_tool(req_id, params)
        if req_id is None:
            return None
        return _rpc_err(req_id, -32601, f"Method not found: {method}")


async def _run_stdio() -> None:
    static_tok = os.environ.get("MCP_BLOG_DELEGATION_TOKEN", "").strip()
    provider = DelegationTokenProvider(static_token=static_tok or None)
    server = BlogMcpServer(token_provider=provider)
    try:
        for line in sys.stdin:
            cleaned = line.strip()
            if not cleaned:
                continue
            try:
                req = json.loads(cleaned)
            except json.JSONDecodeError:
                continue
            if not isinstance(req, dict):
                continue
            resp = await server.handle_rpc(req)
            if resp is not None:
                sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
                sys.stdout.flush()
    finally:
        await server.aclose()


def main() -> None:
    asyncio.run(_run_stdio())


if __name__ == "__main__":
    main()
