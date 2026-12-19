"""FastAPI Streamable HTTP transport (`/mcp`) for Saudade Blog Management MCP Server."""

from __future__ import annotations

import hmac
import uuid
from typing import Any

from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse

from config.settings import settings
from mcp_servers.blog.oauth import request_origin, verify_oauth_access_token
from mcp_servers.blog.server import BlogMcpServer

mcp_blog_router = APIRouter(tags=["mcp-blog"])


def _expected_api_token() -> str:
    return (settings.mcp_blog_api_token or "").strip()


def _verify_bearer(request: Request) -> JSONResponse | None:
    expected = _expected_api_token()
    if not expected:
        return JSONResponse(
            status_code=503,
            content={"error": "mcp_not_configured", "message": "Blog MCP API is disabled."},
        )
    origin = request_origin(request)
    www_auth = (
        f'Bearer resource_metadata="{origin}/.well-known/oauth-protected-resource", '
        'scope="blog:admin"'
    )
    auth = (request.headers.get("authorization") or "").strip()
    if not auth.startswith("Bearer "):
        return JSONResponse(
            status_code=401,
            headers={"WWW-Authenticate": www_auth},
            content={"error": "unauthorized", "message": "Missing Bearer token."},
        )
    provided = auth[len("Bearer ") :].strip()
    is_static = bool(provided) and hmac.compare_digest(provided, expected)
    is_oauth = bool(provided) and verify_oauth_access_token(provided, secret=expected)
    if not (is_static or is_oauth):
        return JSONResponse(
            status_code=401,
            headers={"WWW-Authenticate": www_auth},
            content={"error": "unauthorized", "message": "Invalid Bearer token."},
        )
    return None


def _get_mcp_server(request: Request) -> BlogMcpServer:
    server = getattr(request.app.state, "mcp_blog_server", None)
    if isinstance(server, BlogMcpServer):
        return server
    server = BlogMcpServer()
    request.app.state.mcp_blog_server = server
    return server


def _session_headers(request: Request) -> dict[str, str]:
    sid = (request.headers.get("mcp-session-id") or "").strip() or uuid.uuid4().hex
    return {"Mcp-Session-Id": sid, "Cache-Control": "no-store"}


@mcp_blog_router.post("/mcp")
async def mcp_post(request: Request) -> Response:
    """Handle Streamable HTTP MCP JSON-RPC 2.0 requests (single or batch)."""
    auth_err = _verify_bearer(request)
    if auth_err is not None:
        return auth_err

    try:
        payload: Any = await request.json()
    except ValueError:
        return JSONResponse(
            status_code=400,
            content={
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32700, "message": "Parse error"},
            },
        )

    server = _get_mcp_server(request)
    headers = _session_headers(request)

    if isinstance(payload, list):
        responses: list[dict[str, Any]] = []
        for item in payload:
            if not isinstance(item, dict):
                responses.append(
                    {
                        "jsonrpc": "2.0",
                        "id": None,
                        "error": {"code": -32600, "message": "Invalid Request"},
                    }
                )
                continue
            reply = await server.handle_rpc(item)
            if reply is not None:
                responses.append(reply)
        if not responses:
            return Response(status_code=202, headers=headers)
        return JSONResponse(content=responses, headers=headers)

    if not isinstance(payload, dict):
        return JSONResponse(
            status_code=400,
            content={
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32600, "message": "Invalid Request"},
            },
        )

    reply = await server.handle_rpc(payload)
    if reply is None:
        return Response(status_code=202, headers=headers)
    return JSONResponse(content=reply, headers=headers)


@mcp_blog_router.get("/mcp")
async def mcp_get(request: Request) -> Response:
    """Streamable HTTP spec: reject server-initiated SSE stream cleanly with 405."""
    auth_err = _verify_bearer(request)
    if auth_err is not None:
        return auth_err
    return Response(status_code=405, headers={"Allow": "POST, DELETE"})


@mcp_blog_router.delete("/mcp")
async def mcp_delete(request: Request) -> Response:
    """Close an MCP Streamable HTTP session."""
    auth_err = _verify_bearer(request)
    if auth_err is not None:
        return auth_err
    return Response(status_code=204)
