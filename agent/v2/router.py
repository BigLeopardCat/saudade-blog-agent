"""Clean FastAPI SSE routes for Saudade Agent v2 (`/v2/chat/*` & `/internal/v1/rag/events`)."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import time
from collections.abc import AsyncIterator, Callable
from typing import Any, Literal

import httpx
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import StreamingResponse
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, AnyMessage, HumanMessage, RemoveMessage, ToolMessage
from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.checkpoint.memory import MemorySaver
from langgraph.types import Command, StreamMode
from pydantic import BaseModel, Field, model_validator

from agent.api.authentication import verify_assertion_claims, verify_checkpoint_claims
from agent.scheduling.delegation_store import save_background_delegation
from agent.scheduling.service import DbosSchedulerService
from agent.v2.client import BlogV1Client
from agent.v2.extensions.registry import ExtensionRegistry
from agent.v2.extensions.scheduler import extract_schedule_items
from agent.v2.graph import (
    build_abandoned_tool_messages,
    build_graph,
    build_hitl_resume_command,
    count_interrupt_actions,
    find_dangling_tool_calls,
    format_interrupt_proposal,
    resolve_recursion_limit,
)
from agent.v2.media import build_multimodal_user_content, validate_image_data_uris
from agent.v2.middleware import build_stable_turn_message
from agent.v2.persistence import default_semantic_search
from agent.v2.rag_sync import RagWebhookEvent, handle_rag_event, verify_signature
from agent.v2.runs.manager import RunManager, RunSettler
from agent.v2.runs.store import InMemoryRunStore, RunStore
from agent.v2.state import CallerIdentity, Role, RunContext
from agent.v2.tools import build_tool_registry
from agent.v2.tools.public import format_extension_catalog
from agent.v2.trace import TurnTrace, record_v2_trace, write_trace_sync
from config.settings import settings
from models.media import ModelMediaHandler
from models.session import current_session, session_scope

logger = logging.getLogger(__name__)

router = APIRouter(tags=["v2"])


class ChatStreamRequest(BaseModel):
    conversation_id: int = Field(..., gt=0)
    message: str = Field(default="", max_length=16000)
    page_context: dict[str, Any] | None = None
    chat_quota: dict[str, Any] | None = None
    images: list[str] | None = None
    turn_id: str = Field(default="", max_length=128)

    @model_validator(mode="after")
    def _require_text_or_images(self) -> ChatStreamRequest:
        if not self.message.strip() and not self.images:
            raise ValueError("消息内容和图片不能同时为空")
        return self


class ApprovalResumeRequest(BaseModel):
    conversation_id: int = Field(..., gt=0)
    decision: Literal["approve", "reject"]
    feedback: str | None = Field(default=None, max_length=2000)


class PendingConfirmationRequest(BaseModel):
    conversation_id: int = Field(..., gt=0)
    user_id: int | None = None
    task_id: str | None = None


class DropTurnRequest(BaseModel):
    uid: int | None = None
    turn_id: str = ""


class AutomationControlRequest(BaseModel):
    schedule_id: str = Field(..., min_length=3, max_length=64)
    action: Literal["cancel", "pause", "resume"] = "cancel"
    version: str = ""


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


def _sse(event: str, payload: dict[str, Any]) -> str:
    data = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    return f"event: {event}\ndata: {data}\n\n"


def _tool_update_frames(node_update: dict[str, Any]) -> list[str]:
    frames: list[str] = []
    for msg in node_update.get("messages", []):
        if isinstance(msg, ToolMessage):
            frames.append(
                _sse(
                    "tool_end",
                    {"call_id": msg.tool_call_id, "tool": msg.name, "status": msg.status},
                )
            )
            if isinstance(msg.artifact, dict):
                action = msg.artifact.get("client_action")
                if isinstance(action, dict):
                    frames.append(_sse("client_action", action))
    for action in node_update.get("client_actions", []):
        frames.append(_sse("client_action", action))
    return frames


def _sse_events_from_update(
    data: dict[str, Any],
    *,
    recent_ai_messages: list[AnyMessage] | None = None,
) -> tuple[list[str], bool]:
    """Translate a LangGraph `updates` chunk into SSE frames and an interrupted flag."""
    if "__interrupt__" in data:
        interrupts = data["__interrupt__"]
        raw = interrupts[0].value if interrupts else {}
        proposal = format_interrupt_proposal(raw, messages=recent_ai_messages)
        frame = _sse("approval_request", proposal)
        return [frame], True

    frames: list[str] = []
    agent_update = data.get("agent") or data.get("model")
    if isinstance(agent_update, dict):
        for msg in agent_update.get("messages", []):
            if recent_ai_messages is not None and isinstance(msg, AIMessage):
                recent_ai_messages.append(msg)
            for call in getattr(msg, "tool_calls", []) or []:
                frames.append(
                    _sse("tool_start", {"call_id": call.get("id"), "tool": call.get("name")})
                )

    for node_name in (
        "tools",
        "approval",
        "HumanInTheLoopMiddleware.after_model",
        "ToolCallLimitMiddleware.after_model",
    ):
        node_update = data.get(node_name)
        if isinstance(node_update, dict):
            frames.extend(_tool_update_frames(node_update))
    return frames, False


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
    compiled = build_graph(
        model=model,
        tools=tools,
        role=caller.role,
        checkpointer=runtime.checkpointer,
        registry=registry,
    )
    if runtime._model_factory is None:
        runtime._compiled_graphs[caller.role] = compiled
    return compiled


def _translate_stream_item(
    item: Any,
    trace: TurnTrace,
    reply_chunks: list[str],
    recent_ai_messages: list[AnyMessage] | None = None,
) -> tuple[list[str], bool]:
    if not isinstance(item, tuple) or len(item) != 2:
        return [], False
    mode, data = item
    if mode == "messages" and isinstance(data, tuple) and len(data) == 2:
        chunk, metadata = data
        if (
            isinstance(chunk, AIMessage)
            and isinstance(metadata, dict)
            and metadata.get("langgraph_node") in {"agent", "model"}
            and isinstance(chunk.content, str)
            and chunk.content
        ):
            reply_chunks.append(chunk.content)
            trace.mark_token(chunk.content)
            return [_sse("token", {"text": chunk.content})], False
        return [], False
    if mode == "updates" and isinstance(data, dict):
        trace.record_update(data)
        return _sse_events_from_update(data, recent_ai_messages=recent_ai_messages)
    return [], False


async def _close_stream_iterator(aiter: Any) -> None:
    aclose = getattr(aiter, "aclose", None)
    if callable(aclose):
        try:
            await aclose()
        except BaseException:  # noqa: BLE001
            logger.debug("[v2.stream] suppressed iterator aclose error", exc_info=True)


def _schedule_close_iterator(aiter: Any) -> None:
    if aiter is None:
        return
    with contextlib.suppress(RuntimeError):
        asyncio.get_running_loop().create_task(_close_stream_iterator(aiter))


async def _next_item_bounded(
    aiter: Any,
    *,
    idle_timeout: float,
    total_deadline: float,
) -> tuple[bool, Any]:
    remaining = total_deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("stream_total_timeout")
    step_timeout = min(idle_timeout, remaining)
    reason = "stream_idle_timeout" if idle_timeout <= remaining else "stream_total_timeout"
    try:
        async with asyncio.timeout(step_timeout):
            return True, await aiter.__anext__()
    except StopAsyncIteration:
        return False, None
    except TimeoutError:
        raise TimeoutError(reason) from None


async def _prepare_graph_input(
    graph: Any,
    config: RunnableConfig,
    graph_input: Any,
    *,
    kind: str,
) -> tuple[Any, str | None]:
    """Heal abandoned tool calls on new turns and guard against stale duplicate approvals."""
    aget_state = getattr(graph, "aget_state", None)
    if not callable(aget_state):
        return graph_input, None
    try:
        snapshot = await aget_state(config)
    except Exception:  # noqa: BLE001
        logger.debug("[v2.stream] skipped pre-turn state inspection", exc_info=True)
        return graph_input, None

    if kind == "approval":
        if not getattr(snapshot, "next", None):
            return None, "该确认请求已处理或已过期，无需重复操作。"
        raw_interrupt = _extract_raw_interrupt(snapshot)
        if isinstance(graph_input, Command) and isinstance(graph_input.resume, dict):
            resume_val = graph_input.resume
            if "decisions" not in resume_val and "decision" in resume_val:
                return (
                    build_hitl_resume_command(
                        str(resume_val.get("decision") or "reject"),
                        count=count_interrupt_actions(raw_interrupt),
                        feedback=str(resume_val.get("feedback") or ""),
                    ),
                    None,
                )
        return graph_input, None

    if isinstance(graph_input, dict) and isinstance(graph_input.get("messages"), list):
        values = getattr(snapshot, "values", None)
        existing = values.get("messages", []) if isinstance(values, dict) else []
        dangling = find_dangling_tool_calls(existing)
        if dangling:
            logger.info(
                "[v2.stream] healing %d abandoned tool call(s) before new turn",
                len(dangling),
            )
            repair = build_abandoned_tool_messages(dangling)
            return {**graph_input, "messages": [*repair, *graph_input["messages"]]}, None
    return graph_input, None


def _build_run_config(
    caller: CallerIdentity,
    *,
    with_media_handler: bool = False,
) -> RunnableConfig:
    """Build LangGraph RunnableConfig with zero credentials in `configurable`.

    LangGraph copies `configurable` scalars into persisted checkpoint metadata;
    credentials and caller claims therefore travel exclusively via `RunContext`.
    """
    cfg: RunnableConfig = {
        "configurable": {
            "thread_id": caller.thread_id,
        },
        "recursion_limit": resolve_recursion_limit(),
    }
    if with_media_handler:
        cfg["callbacks"] = [ModelMediaHandler()]
    return cfg


async def _finish_normal_stream(aiter: Any, trace: TurnTrace) -> None:
    if aiter is not None:
        await _close_stream_iterator(aiter)
    await record_v2_trace(trace)


def _build_turn_trace(
    caller: CallerIdentity,
    *,
    kind: str,
    message_preview: str,
    hitl_decision: str | None,
) -> TurnTrace:
    return TurnTrace(
        thread_id=caller.thread_id,
        uid=caller.uid,
        role=caller.role.value,
        conversation_id=caller.conversation_id,
        kind=kind,
        message_preview=message_preview,
        model=settings.active_llm_model,
        hitl_decision=hitl_decision,
    )


def _error_sse_frame(trace: TurnTrace, exc: Exception, thread_id: str) -> str:
    trace.status = "error"
    trace.error = f"{type(exc).__name__}: {exc}"[:300]
    if isinstance(exc, TimeoutError):
        logger.warning("[v2.stream] timed out (%s) for thread=%s", exc, thread_id)
        return _sse(
            "error",
            {
                "code": "TimeoutError",
                "message": "响应超时，请稍后重试。",
                "trace_id": trace.trace_id,
            },
        )
    logger.exception("[v2.stream] execution failed for thread=%s", thread_id)
    return _sse(
        "error",
        {
            "code": type(exc).__name__,
            "message": "处理请求时发生异常，请稍后重试。",
            "trace_id": trace.trace_id,
        },
    )


async def _stream_graph(
    runtime: V2Runtime,
    caller: CallerIdentity,
    graph_input: Any,
    *,
    kind: str = "stream",
    message_preview: str = "",
    hitl_decision: str | None = None,
    slot_lease: SlotLease | None = None,
    thread_lease: ThreadLease | None = None,
    page_context: dict[str, Any] | None = None,
    chat_quota: dict[str, Any] | None = None,
    has_images: bool = False,
) -> AsyncIterator[str]:
    graph = _build_turn_graph(runtime, caller)
    config = _build_run_config(caller, with_media_handler=has_images)
    run_context = RunContext.from_caller(
        caller,
        page_context=page_context,
        chat_quota=chat_quota,
    )
    trace = _build_turn_trace(
        caller, kind=kind, message_preview=message_preview, hitl_decision=hitl_decision
    )
    reply_chunks: list[str] = []
    recent_ai_messages: list[AnyMessage] = []
    interrupted = False
    cancelled = False
    aiter: Any = None
    stream_modes: list[StreamMode] = ["messages", "updates"]
    idle_timeout = float(settings.stream_idle_timeout)
    total_deadline = time.monotonic() + float(settings.stream_total_timeout)

    try:
        yield _sse("accepted", {"thread_id": caller.thread_id, "trace_id": trace.trace_id})
        effective_input, short_circuit = await _prepare_graph_input(
            graph, config, graph_input, kind=kind
        )
        if short_circuit is not None:
            reply_chunks.append(short_circuit)
            trace.mark_token(short_circuit)
            yield _sse("token", {"text": short_circuit})
        else:
            with session_scope(_provider_session_key(caller)):
                aiter = graph.astream(
                    effective_input,
                    config=config,
                    context=run_context,
                    stream_mode=stream_modes,
                ).__aiter__()
                while True:
                    has_item, item = await _next_item_bounded(
                        aiter, idle_timeout=idle_timeout, total_deadline=total_deadline
                    )
                    if not has_item:
                        break
                    frames, did_interrupt = _translate_stream_item(
                        item, trace, reply_chunks, recent_ai_messages
                    )
                    interrupted = interrupted or did_interrupt
                    for frame in frames:
                        yield frame
    except (asyncio.CancelledError, GeneratorExit):
        cancelled = True
        trace.status = "cancelled"
        raise
    except Exception as exc:
        yield _error_sse_frame(trace, exc, caller.thread_id)
        return
    finally:
        if thread_lease is not None:
            thread_lease.release()
        if slot_lease is not None:
            slot_lease.release()
        if cancelled:
            _schedule_close_iterator(aiter)
            write_trace_sync(trace.to_record())
        else:
            await _finish_normal_stream(aiter, trace)

    if not interrupted:
        yield _sse("done", {"reply": "".join(reply_chunks)})


async def _prepend_frame(first: str, rest: AsyncIterator[str]) -> AsyncIterator[str]:
    try:
        yield first
        async for frame in rest:
            yield frame
    finally:
        await _close_stream_iterator(rest)


async def _start_sse_response(
    request: Request,
    runtime: V2Runtime,
    caller: CallerIdentity,
    graph_input: Any,
    *,
    kind: str,
    message_preview: str,
    hitl_decision: str | None = None,
    page_context: dict[str, Any] | None = None,
    chat_quota: dict[str, Any] | None = None,
    has_images: bool = False,
) -> StreamingResponse:
    thread_lease = runtime.thread_guard.try_acquire(caller.thread_id)
    if thread_lease is None:
        raise HTTPException(
            status_code=409,
            detail="当前会话正在处理上一轮请求，请稍候完成后再发送。",
        )
    try:
        lease = _acquire_chat_slot(request)
    except BaseException:
        thread_lease.release()
        raise
    gen = _stream_graph(
        runtime,
        caller,
        graph_input,
        kind=kind,
        message_preview=message_preview,
        hitl_decision=hitl_decision,
        slot_lease=lease,
        thread_lease=thread_lease,
        page_context=page_context,
        chat_quota=chat_quota,
        has_images=has_images,
    )
    try:
        first_frame = await anext(gen)
    except BaseException:
        thread_lease.release()
        if lease is not None:
            lease.release()
        await _close_stream_iterator(gen)
        raise
    return StreamingResponse(
        _prepend_frame(first_frame, gen),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.post("/v2/chat/stream")
async def v2_chat_stream(body: ChatStreamRequest, request: Request) -> StreamingResponse:
    caller = _authenticate(request, body.conversation_id)
    runtime = get_runtime(request)
    try:
        validated_images = validate_image_data_uris(body.images)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    user_content = build_multimodal_user_content(body.message, validated_images)
    preview = body.message.strip() or f"[图片 x{len(validated_images)}]"
    turn_ctx = RunContext.from_caller(caller)
    turn_msg = build_stable_turn_message(user_content, turn_ctx, turn_id=body.turn_id)
    return await _start_sse_response(
        request,
        runtime,
        caller,
        {"messages": [turn_msg]},
        kind="stream",
        message_preview=preview,
        page_context=body.page_context,
        chat_quota=body.chat_quota,
        has_images=bool(validated_images),
    )


@router.post("/v2/chat/approval")
async def v2_chat_approval(body: ApprovalResumeRequest, request: Request) -> StreamingResponse:
    caller = _authenticate(request, body.conversation_id)
    runtime = get_runtime(request)
    resume_cmd: Command[Any] = Command(
        resume={"decision": body.decision, "feedback": body.feedback or ""}
    )
    return await _start_sse_response(
        request,
        runtime,
        caller,
        resume_cmd,
        kind="approval",
        message_preview=f"decision={body.decision}",
        hitl_decision=body.decision,
    )


@router.post("/internal/v1/rag/events")
async def v2_rag_webhook(request: Request) -> dict[str, object]:
    raw_body = await request.body()
    signature = request.headers.get("X-Internal-Signature") or ""
    if not verify_signature(raw_body, signature):
        raise HTTPException(status_code=401, detail="无效的内部同步签名")
    try:
        payload = RagWebhookEvent.model_validate_json(raw_body)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"无效的事件载荷: {exc}") from None
    return handle_rag_event(payload)


def _format_pending_confirmation(proposal: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    raw_items = proposal.get("items")
    items = raw_items if isinstance(raw_items, list) else []
    first_call_id = ""
    fields: list[dict[str, str]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        if not first_call_id and item.get("call_id"):
            first_call_id = str(item["call_id"])
        raw_fields = item.get("fields")
        if isinstance(raw_fields, list) and raw_fields:
            for field in raw_fields:
                if isinstance(field, dict) and field.get("label") and field.get("value"):
                    fields.append({"label": str(field["label"]), "value": str(field["value"])})
        elif item.get("summary"):
            fields.append({"label": "操作", "value": str(item["summary"])})
    task_id = f"v2-{first_call_id or 'pending'}"
    card: dict[str, Any] = {
        "id": task_id,
        "task_id": task_id,
        "token": "hitl-v2",
        "v2": True,
        "q": str(proposal.get("title") or "以下高风险操作需要你确认后才执行："),
        "opts": [
            {"value": "yes", "label": "确认执行"},
            {"value": "no", "label": "取消操作"},
        ],
        "details": {"fields": fields},
    }
    return task_id, card


def _extract_raw_interrupt(snapshot: Any) -> dict[str, Any] | None:
    tasks = getattr(snapshot, "tasks", None) or ()
    for task in tasks:
        interrupts = getattr(task, "interrupts", None) or ()
        for item in interrupts:
            val = getattr(item, "value", None)
            if isinstance(val, dict):
                return val
    return None


def _extract_interrupt_proposal(snapshot: Any) -> dict[str, Any] | None:
    raw = _extract_raw_interrupt(snapshot)
    if raw is None:
        return None
    values = getattr(snapshot, "values", None)
    msgs = values.get("messages", []) if isinstance(values, dict) else None
    return format_interrupt_proposal(raw, messages=msgs)


@router.post("/tasks/confirmation")
async def v2_pending_confirmation(
    body: PendingConfirmationRequest,
    request: Request,
) -> dict[str, Any]:
    """Return the active LangGraph HITL confirmation card for a conversation, if any."""
    caller = _authenticate(request, body.conversation_id)
    runtime = get_runtime(request)
    graph = _build_turn_graph(runtime, caller)
    config = _build_run_config(caller)
    try:
        snapshot = await graph.aget_state(config)
    except Exception:  # noqa: BLE001
        logger.debug("[v2.pending] failed to inspect checkpoint state", exc_info=True)
        return {"task_id": None, "confirmation": None}
    proposal = _extract_interrupt_proposal(snapshot)
    if proposal is None:
        return {"task_id": None, "confirmation": None}
    task_id, card = _format_pending_confirmation(proposal)
    return {"task_id": task_id, "confirmation": card}


@router.delete("/checkpoint/{conversation_id}")
async def v2_delete_checkpoint(conversation_id: int, request: Request) -> dict[str, bool]:
    """Delete a conversation's LangGraph checkpoint thread when deleted on the host."""
    token = (request.headers.get("X-Agent-Assertion") or "").strip()
    claims = verify_checkpoint_claims(
        token,
        conversation_id=conversation_id,
        operation="delete_conversation",
    )
    if not claims:
        raise HTTPException(status_code=401, detail="无效的 checkpoint 清理断言")
    thread_id = f"u{claims['uid']}:c{conversation_id}"
    runtime = get_runtime(request)
    adelete = getattr(runtime.checkpointer, "adelete_thread", None)
    if callable(adelete):
        await adelete(thread_id)
    else:
        delete_sync = getattr(runtime.checkpointer, "delete_thread", None)
        if callable(delete_sync):
            delete_sync(thread_id)
    logger.info("[v2.checkpoint] deleted thread=%s", thread_id)
    return {"deleted": True}


def _select_drop_turn_ids(messages: list[AnyMessage], turn_id: str) -> list[str]:
    """Identify message IDs from the discarded user turn (or latest user turn) to tail."""
    clean_turn = turn_id.strip()
    cut_idx = -1
    if clean_turn:
        for idx in range(len(messages) - 1, -1, -1):
            msg = messages[idx]
            if not isinstance(msg, HumanMessage):
                continue
            extra = msg.additional_kwargs if isinstance(msg.additional_kwargs, dict) else {}
            if extra.get("lc_source") == "summarization":
                continue
            if str(msg.id or "") == clean_turn or str(extra.get("turn_id") or "") == clean_turn:
                cut_idx = idx
                break
    if cut_idx < 0:
        for idx in range(len(messages) - 1, -1, -1):
            msg = messages[idx]
            if not isinstance(msg, HumanMessage):
                continue
            extra = msg.additional_kwargs if isinstance(msg.additional_kwargs, dict) else {}
            if extra.get("lc_source") == "summarization":
                continue
            cut_idx = idx
            break
    if cut_idx < 0:
        return []
    return [str(m.id) for m in messages[cut_idx:] if getattr(m, "id", None)]


@router.post("/checkpoint/{conversation_id}/drop_turn")
async def v2_drop_checkpoint_turn(
    conversation_id: int,
    body: DropTurnRequest,
    request: Request,
) -> dict[str, Any]:
    """Roll back the discarded user turn (and trailing AI/Tool messages) in LangGraph state."""
    token = (request.headers.get("X-Agent-Assertion") or "").strip()
    claims = verify_checkpoint_claims(
        token,
        conversation_id=conversation_id,
        operation="drop_turn",
    )
    if not claims:
        raise HTTPException(status_code=401, detail="无效的 checkpoint 清理断言")
    caller = CallerIdentity(uid=claims["uid"], role=Role.USER, conversation_id=conversation_id)
    runtime = get_runtime(request)
    removed = 0
    if runtime.thread_guard.is_active(caller.thread_id):
        raise HTTPException(status_code=409, detail="该会话仍在执行中，暂不可回滚")
    try:
        graph = _build_turn_graph(runtime, caller)
        config = _build_run_config(caller)
        aget_state = getattr(graph, "aget_state", None)
        aupdate_state = getattr(graph, "aupdate_state", None)
        if callable(aget_state) and callable(aupdate_state):
            snapshot = await aget_state(config)
            values = getattr(snapshot, "values", None)
            existing = list(values.get("messages", [])) if isinstance(values, dict) else []
            target_turn = body.turn_id.strip() or str(claims.get("turn_id") or "").strip()
            drop_ids = _select_drop_turn_ids(existing, target_turn)
            if drop_ids:
                await aupdate_state(
                    config,
                    {"messages": [RemoveMessage(id=mid) for mid in drop_ids]},
                )
                removed = len(drop_ids)
                logger.info(
                    "[v2.checkpoint] dropped %d messages from thread=%s turn_id=%s",
                    removed,
                    caller.thread_id,
                    target_turn or "-",
                )
    except HTTPException:
        raise
    except Exception:  # noqa: BLE001
        logger.warning(
            "[v2.checkpoint] failed to drop turn from thread=%s",
            caller.thread_id,
            exc_info=True,
        )
    return {"dropped": True, "removed": removed}


@router.get("/automations")
async def v2_list_automations(request: Request) -> dict[str, Any]:
    """List durable DBOS schedules owned by the authenticated administrator."""
    caller = _authenticate(request, 0)
    if not caller.role.is_admin:
        raise HTTPException(status_code=403, detail="仅管理员可查看后台定时任务")
    runtime = get_runtime(request)
    if runtime.scheduler is None:
        return {"items": []}
    records = await runtime.scheduler.list_for_owner(caller.uid)
    return {"items": extract_schedule_items(records)}


@router.post("/automations/control")
async def v2_control_automation(
    body: AutomationControlRequest,
    request: Request,
) -> dict[str, Any]:
    """Cancel, pause, or resume an administrator's DBOS schedule from the task panel."""
    caller = _authenticate(request, 0)
    if not caller.role.is_admin:
        raise HTTPException(status_code=403, detail="仅管理员可操作后台定时任务")
    runtime = get_runtime(request)
    if runtime.scheduler is None:
        raise HTTPException(status_code=503, detail="后台定时任务服务未启用")
    if body.action == "pause":
        ok, message = await runtime.scheduler.pause_for_owner(caller.uid, body.schedule_id)
    elif body.action == "resume":
        ok, message = await runtime.scheduler.resume_for_owner(caller.uid, body.schedule_id)
    else:
        ok, message = await runtime.scheduler.cancel_for_owner(
            caller.uid,
            body.schedule_id,
            expected_version=body.version,
        )
    if not ok:
        raise HTTPException(status_code=409, detail=message)
    return {"ok": True, "schedule_id": body.schedule_id, "action": body.action, "message": message}
