"""ASGI application entrypoint: uvicorn agent.main:app --host 127.0.0.1 --port 8010."""

from __future__ import annotations

from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as _pkg_version

from fastapi import FastAPI

from agent.api.lifecycle import lifespan
from agent.api.middleware import BodyLimitMiddleware, trace_id_middleware
from agent.api.routes import operations
from agent.v2.router import router as v2_router
from agent.v2.runs.routes import runs_router
from mcp_servers.blog.http_router import mcp_blog_router
from mcp_servers.blog.oauth import mcp_oauth_router


def app_version() -> str:
    try:
        return _pkg_version("saudade-agent")
    except PackageNotFoundError:
        return "2.0.0+source"


def create_app() -> FastAPI:
    application = FastAPI(title="Saudade Blog Agent v2", version=app_version(), lifespan=lifespan)
    application.state.runtime = None
    application.state.v2_runtime = None
    application.state.run_manager = None
    application.state.chat_slots = None
    application.state.mcp_blog_server = None
    application.add_middleware(BodyLimitMiddleware)
    application.middleware("http")(trace_id_middleware)

    application.include_router(operations.router)
    application.include_router(v2_router)
    application.include_router(runs_router)
    application.include_router(mcp_oauth_router)
    application.include_router(mcp_blog_router)
    return application


app = create_app()
