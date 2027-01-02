"""Runtime state, concurrency leases, authentication, and graph assembly for Agent v2."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import time
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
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
from agent.v2.client import BlogV1Client, _host_base_url
from agent.v2.extensions.registry import ExtensionRegistry
from agent.v2.fallback import FallbackStats
from agent.v2.graph import build_graph, resolve_recursion_limit
from agent.v2.memory import UserMemoryStore
from agent.v2.persistence import default_semantic_search
from agent.v2.redaction import redact_secrets
from agent.v2.runs.manager import RunManager, RunSettler
from agent.v2.runs.settler import sign_internal_request_headers
from agent.v2.runs.store import InMemoryRunStore, RunStore
from agent.v2.state import CallerIdentity, Role, RunContext
from agent.v2.steward.store import StewardStore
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
        fallback_model_factory: Callable[[], Sequence[BaseChatModel]] | None = None,
        checkpointer: BaseCheckpointSaver[Any] | None = None,
        client: BlogV1Client | None = None,
        extensions: ExtensionRegistry | None = None,
        semantic_search: Callable[[str, int], list[dict[str, Any]]] | None = None,
        scheduler: DbosSchedulerService | None = None,
        run_store: RunStore | None = None,
        slot_pool: ChatSlotPool | None = None,
        settler: RunSettler | None = None,
        steward_store: StewardStore | None = None,
        user_memory_store: UserMemoryStore | None = None,
    ) -> None:
        self._model_factory = model_factory
        self._fallback_model_factory = fallback_model_factory
        self.fallback_stats = FallbackStats()
        self.checkpointer: BaseCheckpointSaver[Any] = checkpointer or MemorySaver()
        self.client = client or BlogV1Client()
        self.extensions = extensions or ExtensionRegistry([])
        self.scheduler = scheduler
        self.steward_store = steward_store
        self.user_memory_store = user_memory_store
        self.semantic_search = (
            semantic_search if semantic_search is not None else default_semantic_search
        )
        self._llm_http_client: httpx.AsyncClient | None = None
        self._llm_http_loop: asyncio.AbstractEventLoop | None = None
        self._internal_http_client: httpx.AsyncClient | None = None
        self._compiled_graphs: dict[Role, Any] = {}
        self._support_extension_catalog: str = ""
        self._support_ext_refreshed_at: float = 0.0
        self._support_ext_refresh_task: asyncio.Task[None] | None = None
        self._directives_cache: tuple[tuple[str, datetime | None], ...] = ()
        self._directives_refreshed_at: float = 0.0
        self.run_store: RunStore = run_store or InMemoryRunStore()
        self.run_manager = RunManager(
            store=self.run_store,
            graph_builder=lambda caller: _build_turn_graph(self, caller),
            checkpointer=self.checkpointer,
            slot_pool=slot_pool,
            settler=settler,
            context_enricher=self.enrich_run_context,
            on_run_succeeded=self.on_run_succeeded,
            article_exists_check=(
                self.verify_article_exists if model_factory is None else None
            ),
        )

    async def verify_article_exists(self, article_id: int) -> bool | None:
        """Fast check verifying whether an unreferenced `/article/<id>` exists publicly."""
        if article_id <= 0:
            return False
        try:
            res = await asyncio.wait_for(
                self.client.get(f"/api/v1/public/articles/{article_id}"),
                timeout=1.5,
            )
        except Exception:  # noqa: BLE001
            return None
        if res.ok:
            return True
        if res.status in {403, 404}:
            return False
        return None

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

    def get_fallback_models(self) -> tuple[BaseChatModel, ...]:
        if self._fallback_model_factory is not None:
            return tuple(self._fallback_model_factory())
        if self._model_factory is not None:
            return ()
        from models.llm import get_fallback_llm

        fallback = get_fallback_llm()
        return (fallback,) if fallback is not None else ()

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

    def get_summary_fallback_models(self) -> tuple[BaseChatModel, ...]:
        """Return fast non-thinking, non-streaming fallback LLM(s) for summarization."""
        if self._fallback_model_factory is not None:
            return tuple(self._fallback_model_factory())
        if self._model_factory is not None:
            return ()
        from models.llm import get_fallback_llm

        http_client = self._get_llm_http_client()
        kwargs: dict[str, Any] = {
            "enable_thinking": False,
            "streaming": False,
            "max_tokens": 1024,
        }
        if http_client is not None:
            kwargs["http_async_client"] = http_client
        fallback = get_fallback_llm(**kwargs)
        return (fallback,) if fallback is not None else ()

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

    async def load_admin_memories(self, uid: int) -> tuple[str, ...]:
        """Load up to 8 active admin preference/rule entries from shared `steward_memory`."""
        if self.steward_store is None or uid <= 0:
            return ()
        try:
            items = await self.steward_store.list_memory(uid, active_only=True)
        except Exception:  # noqa: BLE001
            logger.debug("[v2.runtime] failed to load admin memories", exc_info=True)
            return ()
        lines: list[str] = []
        for item in items:
            if item.kind not in {"preference", "rule"}:
                continue
            content = " ".join(item.content.split())[:180]
            if content:
                lines.append(f"[{item.kind}/{item.key}] {content}")
            if len(lines) >= 8:
                break
        return tuple(lines)

    def invalidate_directives_cache(self) -> None:
        """Expire the in-process site directives cache after an `ops_memory` mutation."""
        self._directives_refreshed_at = 0.0
        self._directives_cache = ()

    async def load_site_directives(self) -> tuple[str, ...]:
        """Load active, non-expired site-wide temporary directives (30s TTL cache)."""
        if self.steward_store is None:
            return ()
        now_utc = datetime.now(UTC)
        now_mono = time.monotonic()
        cache_fresh = (
            self._directives_refreshed_at > 0.0
            and (now_mono - self._directives_refreshed_at) < 30.0
        )
        if cache_fresh:
            return tuple(
                text for text, exp in self._directives_cache if exp is None or exp > now_utc
            )
        try:
            items = await self.steward_store.list_active_directives(limit=6)
        except Exception:  # noqa: BLE001
            logger.debug("[v2.runtime] failed to load site directives", exc_info=True)
            return tuple(
                text for text, exp in self._directives_cache if exp is None or exp > now_utc
            )
        cached: list[tuple[str, datetime | None]] = []
        for item in items:
            content = " ".join(item.content.split())[:220]
            if not content:
                continue
            exp_dt: datetime | None = None
            if item.expires_at:
                try:
                    parsed = datetime.fromisoformat(item.expires_at.replace("Z", "+00:00"))
                    exp_dt = (
                        parsed.replace(tzinfo=UTC)
                        if parsed.tzinfo is None
                        else parsed.astimezone(UTC)
                    )
                except ValueError:
                    exp_dt = None
            if exp_dt is not None and exp_dt <= now_utc:
                continue
            cached.append((f"[{item.key}] {content}", exp_dt))
        self._directives_cache = tuple(cached)
        self._directives_refreshed_at = now_mono
        return tuple(text for text, _ in cached)

    def _get_internal_http(self) -> httpx.AsyncClient:
        if self._internal_http_client is None or self._internal_http_client.is_closed:
            self._internal_http_client = httpx.AsyncClient(
                timeout=httpx.Timeout(2.0),
                transport=getattr(self.client, "_transport", None),
                trust_env=False,
            )
        return self._internal_http_client

    async def load_pending_escalation_receipts(
        self, uid: int, conversation_id: int
    ) -> tuple[tuple[str, ...], tuple[int, ...]]:
        """Fetch resolved, unconsumed async escalation receipts for `(uid, conversation_id)`."""
        secret = settings.internal_message_secret.strip()
        if uid <= 0 or conversation_id <= 0 or not secret:
            return (), ()
        base = _host_base_url().rstrip("/")
        path_and_query = (
            f"/api/v1/internal/escalations/pending-injection"
            f"?user_id={uid}&conversation_id={conversation_id}"
        )
        try:
            http = self._get_internal_http()
            resp = await http.get(
                f"{base}{path_and_query}",
                headers=sign_internal_request_headers(
                    "GET", path_and_query, secret=secret
                ),
            )
            if not resp.is_success:
                return (), ()
            payload = resp.json()
            raw_items = payload.get("data") if isinstance(payload, dict) else None
            if not isinstance(raw_items, list) or not raw_items:
                return (), ()
        except Exception:  # noqa: BLE001
            logger.debug("[v2.runtime] failed to load pending escalation receipts", exc_info=True)
            return (), ()

        lines: list[str] = []
        case_ids: list[int] = []
        for item in raw_items[:3]:
            if not isinstance(item, dict):
                continue
            cid = item.get("caseId") or item.get("case_id")
            if not isinstance(cid, int) or cid <= 0:
                continue
            status = str(item.get("status") or "resolved")
            cat = str(item.get("category") or "other")
            raw_note = str(item.get("staffNote") or item.get("staff_note") or "").strip()
            safe_note = redact_secrets(" ".join(raw_note.split()), profile="strict")[:240]
            lines.append(
                f"协作单 #{cid}（{cat}，状态：{status}）：{safe_note or '运营已完成处理'}"
            )
            case_ids.append(cid)
        return tuple(lines), tuple(case_ids)

    async def mark_escalation_receipts_injected(
        self, uid: int, conversation_id: int, case_ids: Sequence[int]
    ) -> None:
        """Atomically mark injected async escalation receipts consumed after turn completion."""
        secret = settings.internal_message_secret.strip()
        ids = [int(cid) for cid in case_ids if isinstance(cid, int) and cid > 0]
        if uid <= 0 or conversation_id <= 0 or not ids or not secret:
            return
        base = _host_base_url().rstrip("/")
        path = "/api/v1/internal/escalations/mark-injected"
        body = json.dumps(
            {
                "user_id": uid,
                "conversation_id": conversation_id,
                "case_ids": ids,
            },
            separators=(",", ":"),
            ensure_ascii=False,
        ).encode("utf-8")
        try:
            http = self._get_internal_http()
            await http.post(
                f"{base}{path}",
                content=body,
                headers={
                    **sign_internal_request_headers("POST", path, body, secret=secret),
                    "Content-Type": "application/json",
                },
            )
        except Exception:  # noqa: BLE001
            logger.debug("[v2.runtime] failed to mark escalation receipts injected", exc_info=True)

    async def load_user_memories(self, uid: int, *, query: str = "") -> tuple[str, ...]:
        """Recall up to 6 cross-session preference/interest memories for an authenticated user."""
        if self.user_memory_store is None or uid <= 0:
            return ()
        try:
            all_rows = await self.user_memory_store.list_for_user(uid)
            if not all_rows:
                return ()
            query_vec: list[float] | None = None
            has_semantic_candidates = any(
                m.namespace != "preference" and m.embedding is not None for m in all_rows
            )
            if (
                has_semantic_candidates
                and query.strip()
                and settings.rag_hybrid_enabled
                and settings.embedding_base_url.strip()
                and settings.embedding_model.strip()
            ):
                with contextlib.suppress(Exception):
                    from agent.v2.rag.worker import embed_texts_openai_compatible

                    vecs = await asyncio.wait_for(
                        embed_texts_openai_compatible([query.strip()], input_kind="query"),
                        timeout=1.5,
                    )
                    if vecs:
                        query_vec = vecs[0]
            recalled = await self.user_memory_store.recall_for_turn(
                uid,
                query_vector=query_vec,
                max_prefs=3,
                max_semantic=3,
            )
        except Exception:  # noqa: BLE001
            logger.debug("[v2.runtime] failed to load user memories", exc_info=True)
            return ()
        lines: list[str] = []
        total_chars = 0
        for item in recalled:
            entry = f"[{item.namespace}/{item.mem_key}] {item.content}"
            if total_chars + len(entry) > 600 and lines:
                break
            lines.append(entry)
            total_chars += len(entry)
        return tuple(lines)

    async def enrich_run_context(self, caller: CallerIdentity, ctx: RunContext) -> RunContext:
        """Attach site directives, user/admin memories & escalation receipts (fail-open)."""
        directives = await self.load_site_directives()
        user_memories = (
            await self.load_user_memories(caller.uid, query=ctx.query_preview)
            if caller.role.is_authenticated and caller.uid > 0
            else ()
        )
        memories = await self.load_admin_memories(caller.uid) if caller.role.is_admin else ()
        receipts, case_ids = (
            await self.load_pending_escalation_receipts(caller.uid, caller.conversation_id)
            if caller.role.is_authenticated and caller.conversation_id > 0
            else ((), ())
        )
        if not directives and not user_memories and not memories and not receipts:
            return ctx
        return RunContext.from_caller(
            caller,
            trace_id=ctx.trace_id,
            actor_kind=ctx.actor_kind,
            page_context=ctx.page_context,
            chat_quota=ctx.chat_quota,
            admin_memories=memories,
            user_memories=user_memories,
            site_directives=directives,
            escalation_receipts=receipts,
            injected_escalation_ids=case_ids,
            approval_policy=ctx.approval_policy,
            query_preview=ctx.query_preview,
            now=ctx.now,
        )

    async def on_run_succeeded(self, caller: CallerIdentity, ctx: RunContext) -> None:
        """Consume any escalation receipts that were delivered in a completed turn."""
        if ctx.injected_escalation_ids:
            await self.mark_escalation_receipts_injected(
                caller.uid, caller.conversation_id, ctx.injected_escalation_ids
            )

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
        if self._internal_http_client is not None and not self._internal_http_client.is_closed:
            await self._internal_http_client.aclose()
        self._internal_http_client = None
        if self.scheduler is not None:
            await self.scheduler.aclose()
        await self.client.aclose()


_DEFAULT_RUNTIME = V2Runtime()


def get_runtime(request: Request) -> V2Runtime:
    rt = getattr(request.app.state, "v2_runtime", None)
    return rt if isinstance(rt, V2Runtime) else _DEFAULT_RUNTIME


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
        steward_store=runtime.steward_store,
        user_memory_store=runtime.user_memory_store,
        on_memory_changed=runtime.invalidate_directives_cache,
    )
    tools = registry.tools_for_role(caller.role)
    with session_scope(_provider_session_key(caller)):
        model = runtime.get_model()
        fallback_models = runtime.get_fallback_models()
        summary_model = (
            model if runtime._model_factory is not None else runtime.get_summary_model()
        )
        summary_fallbacks = (
            ()
            if runtime._model_factory is not None
            else runtime.get_summary_fallback_models()
        )
    compiled = build_graph(
        model=model,
        summary_model=summary_model,
        summary_fallback_models=summary_fallbacks,
        fallback_models=fallback_models,
        fallback_stats=runtime.fallback_stats,
        tools=tools,
        role=caller.role,
        checkpointer=runtime.checkpointer,
        registry=registry,
        enable_summarization=runtime._model_factory is None,
    )
    if runtime._model_factory is None:
        runtime._compiled_graphs[caller.role] = compiled
    return compiled


def _build_run_config(caller: CallerIdentity) -> RunnableConfig:
    """Build LangGraph RunnableConfig with zero credentials in `configurable`.

    LangGraph copies `configurable` scalars into persisted checkpoint metadata;
    credentials and caller claims therefore travel exclusively via `RunContext`.
    """
    return {
        "configurable": {
            "thread_id": caller.thread_id,
        },
        "recursion_limit": resolve_recursion_limit(),
    }
