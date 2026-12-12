"""Smoke tests for the clean v2 FastAPI entrypoint and operational probes."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, patch

import httpx

from agent.main import create_app


def test_v2_asgi_app_health_version_and_routes() -> None:
    app = create_app()
    paths = set(app.openapi()["paths"])
    assert {
        "/health",
        "/ready",
        "/version",
        "/v2/chat/stream",
        "/v2/chat/approval",
        "/internal/v1/rag/events",
    } <= paths

    async def _probe() -> None:
        with patch("agent.api.lifecycle._warm_rag_background", new=AsyncMock()):
            async with app.router.lifespan_context(app):
                transport = httpx.ASGITransport(app=app)
                async with httpx.AsyncClient(
                    transport=transport, base_url="http://testserver"
                ) as cli:
                    health = await cli.get("/health")
                    assert health.status_code == 200
                    body = health.json()
                    assert body["status"] == "ok"
                    assert body["agent_ready"] is True
                    assert body["runtime"] == "langgraph-v2"

                    version = await cli.get("/version")
                    assert version.status_code == 200
                    assert "python" in version.json()

                    ready = await cli.get("/ready")
                    assert ready.status_code in (200, 503)
                    assert "ready" in ready.json()

                    unauth_stream = await cli.post(
                        "/v2/chat/stream",
                        json={"conversation_id": 1, "message": "你好"},
                    )
                    assert unauth_stream.status_code == 401

    asyncio.run(_probe())
