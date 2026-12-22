"""Runtime state, concurrency leases, authentication, and graph assembly for Agent v2."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
import time
from collections.abc import Callable
from typing import Any

import httpx
from fastapi import HTTPException, Request
from langchain_core.language_models import BaseChatModel
from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.checkpoint.memory import MemorySaver

from agent.api.authentication import verify_assertion_claims
from agent.scheduling.delegation_store import save_background_delegation
from agent.scheduling.service import DbosSchedulerService
from agent.v2.client import BlogV1Client
from agent.v2.extensions.registry import ExtensionRegistry
from agent.v2.graph import build_graph, resolve_recursion_limit
from agent.v2.persistence import default_semantic_search
from agent.v2.runs.manager import RunManager, RunSettler
from agent.v2.runs.store import InMemoryRunStore, RunStore
from agent.v2.state import CallerIdentity, Role
from agent.v2.tools import build_tool_registry
from agent.v2.tools.public import format_extension_catalog
from config.settings import settings
from models.session import current_session, session_scope

logger = logging.getLogger(__name__)


class SlotLease:
    """Idempotent single-use concurrency lease that guards against slot leaks."""

    def __init__(self, pool: ChatSlotPool) -> None:
        self._pool = pool
        self._released = False

    def release(self) -> None:
        if not self._released:
            self._released = True
            self._pool._release_one()

    def __del__(self) -> None:
        self.release()


class ChatSlotPool:
    """Non-blocking concurrency gate for SSE turns with public utilization metrics."""

    def __init__(self, limit: int) -> None:
        self.limit = max(1, int(limit))
        self._in_use = 0

    @property
    def in_use(self) -> int:
        return self._in_use

    @property
    def available(self) -> int:
        return max(0, self.limit - self._in_use)

    def try_acquire(self) -> SlotLease | None:
        if self._in_use >= self.limit:
            return None
        self._in_use += 1
        return SlotLease(self)

    def _release_one(self) -> None:
        if self._in_use > 0:
            self._in_use -= 1


class ThreadLease:
    """Idempotent per-thread single-active guard lease."""

    def __init__(self, guard: ThreadRunGuard, thread_id: str) -> None:
        self._guard = guard
        self._thread_id = thread_id
        self._released = False

    def release(self) -> None:
        if not self._released:
            self._released = True
            self._guard._release(self._thread_id)


class ThreadRunGuard:
    """Enforces at most one active stream/run per `thread_id` in this process."""

    def __init__(self) -> None:
        self._active: set[str] = set()

    def is_active(self, thread_id: str) -> bool:
        return thread_id in self._active

    def try_acquire(self, thread_id: str) -> ThreadLease | None:
        if thread_id in self._active:
            return None
        self._active.add(thread_id)
        return ThreadLease(self, thread_id)

    def _release(self, thread_id: str) -> None:
        self._active.discard(thread_id)


async def _inject_provider_session_header(request: httpx.Request) -> None:
    """Attach per-conversation OpenCode routing affinity on a shared pooled HTTP client."""
    if (settings.llm_provider or "").strip().lower() != "opencode":
        return
    sid = current_session()
    if sid:
        request.headers["x-opencode-session"] = sid


class V2Runtime:
    """Thin container holding the v2 model factory, checkpointer, and HTTP client."""

    def __init__(
        self,
        *,
        model_factory: Callable[[], BaseChatModel] | None = None,
        checkpointer: BaseCheckpointSaver[Any] | None = None,
        client: BlogV1Client | None = None,
        extensions: ExtensionRegistry | None = None,
        semantic_search: Callable[[str, int], list[dict[str, Any]]] | None = None,
        scheduler: DbosSchedulerService | None = None,
        run_store: RunStore | None = None,
        slot_pool: ChatSlotPool | None = None,
        settler: RunSettler | None = None,
    ) -> None:
        self._model_factory = model_factory
        self.checkpointer: BaseCheckpointSaver[Any] = checkpointer or MemorySaver()
        self.client = client or BlogV1Client()
        self.extensions = extensions or ExtensionRegistry([])
        self.scheduler = scheduler
        self.semantic_search = (
            semantic_search if semantic_search is not None else default_semantic_search
        )
        self._llm_http_client: httpx.AsyncClient | None = None
        self._llm_http_loop: asyncio.AbstractEventLoop | None = None
        self._compiled_graphs: dict[Role, Any] = {}
        self._support_extension_catalog: str = ""
        self._support_ext_refreshed_at: float = 0.0
        self._support_ext_refresh_task: asyncio.Task[None] | None = None
        self.thread_guard = ThreadRunGuard()
        self.run_store: RunStore = run_store or InMemoryRunStore()
        self.run_manager = RunManager(
            store=self.run_store,
            graph_builder=lambda caller: _build_turn_graph(self, caller),
            checkpointer=self.checkpointer,
            slot_pool=slot_pool,
            settler=settler,
        )

    def _get_llm_http_client(self) -> httpx.AsyncClient | None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return None
        if (
            self._llm_http_client is None
            or self._llm_http_client.is_closed
            or self._llm_http_loop is not loop
        ):
            llm_timeout = float(settings.llm_timeout)
            self._llm_http_client = httpx.AsyncClient(
                timeout=httpx.Timeout(
                    llm_timeout,
                    connect=min(10.0, llm_timeout),
                    pool=10.0,
                ),
                limits=httpx.Limits(
                    max_connections=32,
                    max_keepalive_connections=16,
                    keepalive_expiry=60.0,
                ),
                event_hooks={"request": [_inject_provider_session_header]},
            )
            self._llm_http_loop = loop
            self._compiled_graphs.clear()
        return self._llm_http_client

    def get_model(self) -> BaseChatModel:
        if self._model_factory is not None:
            return self._model_factory()
        from models.llm import get_llm

        http_client = self._get_llm_http_client()
        if http_client is not None:
            return get_llm(http_async_client=http_client)
        return get_llm()

    def get_summary_model(self) -> BaseChatModel:
        """Return a fast non-thinking, non-streaming LLM dedicated to history summarization."""
        if self._model_factory is not None:
            return self._model_factory()
        from models.llm import get_llm

        http_client = self._get_llm_http_client()
        kwargs: dict[str, Any] = {
            "enable_thinking": False,
            "streaming": False,
            "max_tokens": 1024,
        }
        if http_client is not None:
            kwargs["http_async_client"] = http_client
        return get_llm(**kwargs)

    @property
    def support_extension_catalog(self) -> str:
        """Compact L1 directory of active support extension categories."""
        return self._support_extension_catalog

    async def refresh_support_extensions(self, *, force: bool = False) -> str:
        """Refresh the L1 extension catalog from `/api/v1/public/support/topics` (300s TTL)."""
        now = time.monotonic()
        fresh = self._support_ext_refreshed_at > 0 and (now - self._support_ext_refreshed_at) < 300
        if not force and fresh:
            return self._support_extension_catalog
        self._support_ext_refreshed_at = now
        try:
            res = await self.client.get("/api/v1/public/support/topics")
        except Exception:  # noqa: BLE001
            logger.warning("[v2.extensions] support topics catalog refresh failed", exc_info=True)
            return self._support_extension_catalog
        if not res.ok or not isinstance(res.data, list):
            return self._support_extension_catalog
        rows = [item for item in res.data if isinstance(item, dict)]
        catalog = format_extension_catalog(rows)
        if catalog != self._support_extension_catalog:
            self._support_extension_catalog = catalog
            self._compiled_graphs.clear()
            logger.info(
                "[v2.extensions] updated support extension catalog: %s",
                catalog or "(empty)",
            )
        return self._support_extension_catalog

    def schedule_support_extensions_refresh(self) -> None:
        """Non-blocking background TTL refresh so turns never wait on catalog IO."""
        if self._model_factory is not None:
            return
        if time.monotonic() - self._support_ext_refreshed_at < 300.0:
            return
        task = self._support_ext_refresh_task
        if task is not None and not task.done():
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return

        async def _bg() -> None:
            await self.refresh_support_extensions(force=True)

        self._support_ext_refresh_task = loop.create_task(_bg())

    async def aclose(self) -> None:
        if self._support_ext_refresh_task is not None and not self._support_ext_refresh_task.done():
            self._support_ext_refresh_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._support_ext_refresh_task
        await self.run_manager.aclose()
        if self._llm_http_client is not None and not self._llm_http_client.is_closed:
            await self._llm_http_client.aclose()
        self._llm_http_client = None
        self._llm_http_loop = None
        if self.scheduler is not None:
            await self.scheduler.aclose()
        await self.client.aclose()


_DEFAULT_RUNTIME = V2Runtime()


def get_runtime(request: Request) -> V2Runtime:
    rt = getattr(request.app.state, "v2_runtime", None)
    return rt if isinstance(rt, V2Runtime) else _DEFAULT_RUNTIME


def _acquire_chat_slot(request: Request) -> SlotLease | None:
    pool = getattr(request.app.state, "chat_slots", None)
    if not isinstance(pool, ChatSlotPool):
        return None
    lease = pool.try_acquire()
    if lease is None:
        raise HTTPException(status_code=429, detail="当前并发对话已满，请稍后再试。")
    return lease


def _authenticate(request: Request, conversation_id: int) -> CallerIdentity:
    token = (request.headers.get("X-Agent-Assertion") or "").strip()
    claims = verify_assertion_claims(token) if token else None
    if not claims:
        raise HTTPException(status_code=401, detail="缺少有效的服务间身份断言")
    caller = CallerIdentity.from_claims(
        uid=int(claims["uid"]),
        role=claims.get("role"),
        delegation_token=str(claims.get("delegation") or ""),
        conversation_id=conversation_id,
    )
    bg_token = str(claims.get("background_delegation") or "").strip()
    if caller.role.is_admin and bg_token:
        save_background_delegation(caller.uid, bg_token)
    return caller


def _provider_session_key(caller: CallerIdentity) -> str:
    """Stable, opaque routing key partitioned by `(uid, role, conversation_id)`."""
    raw = f"saudade-v2:{caller.uid}:{caller.role.value}:{caller.conversation_id}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _build_turn_graph(runtime: V2Runtime, caller: CallerIdentity) -> Any:
    """Return a per-role precompiled graph in production, or build per-turn for test factories."""
    runtime.schedule_support_extensions_refresh()
    if runtime._model_factory is None:
        cached = runtime._compiled_graphs.get(caller.role)
        if cached is not None:
            return cached
    extra = runtime.extensions.tools_for(caller.role, runtime.client)
    registry = build_tool_registry(
        role=caller.role,
        client=runtime.client,
        semantic_search=runtime.semantic_search,
        extra_tools=extra,
        extension_catalog=runtime.support_extension_catalog,
    )
    tools = registry.tools_for_role(caller.role)
    with session_scope(_provider_session_key(caller)):
        model = runtime.get_model()
        summary_model = (
            model if runtime._model_factory is not None else runtime.get_summary_model()
        )
    compiled = build_graph(
        model=model,
        summary_model=summary_model,
        tools=tools,
        role=caller.role,
        checkpointer=runtime.checkpointer,
        registry=registry,
        enable_summarization=runtime._model_factory is None,
    )
    if runtime._model_factory is None:
        runtime._compiled_graphs[caller.role] = compiled
    return compiled


def _build_run_config(
    caller: CallerIdentity,
    *,
    with_media_handler: bool = False,
) -> RunnableConfig:
    """Build LangGraph RunnableConfig with zero credentials in `configurable`.

    LangGraph copies `configurable` scalars into persisted checkpoint metadata;
    credentials and caller claims therefore travel exclusively via `RunContext`.
    """
    _ = with_media_handler
    return {
        "configurable": {
            "thread_id": caller.thread_id,
        },
        "recursion_limit": resolve_recursion_limit(),
    }
