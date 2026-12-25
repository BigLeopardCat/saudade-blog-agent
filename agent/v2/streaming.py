"""SSE framing, stream translation, bounded iteration, and HITL interrupt helpers for Agent v2."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
from collections.abc import AsyncIterator
from typing import Any

from fastapi import HTTPException, Request
from fastapi.responses import StreamingResponse
from langchain_core.messages import AIMessage, AnyMessage, ToolMessage
from langchain_core.runnables import RunnableConfig
from langgraph.types import Command, StreamMode

from agent.v2.graph import (
    build_abandoned_tool_messages,
    build_hitl_resume_command,
    count_interrupt_actions,
    find_dangling_tool_calls,
    format_interrupt_proposal,
)
from agent.v2.middleware import turn_tool_dedup_scope
from agent.v2.runtime import (
    SlotLease,
    ThreadLease,
    V2Runtime,
    _acquire_chat_slot,
    _build_run_config,
    _build_turn_graph,
    _provider_session_key,
)
from agent.v2.state import CallerIdentity, RunContext
from agent.v2.trace import TurnTrace, record_v2_trace, write_trace_sync
from config.settings import settings
from models.session import session_scope

logger = logging.getLogger(__name__)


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


async def _prepare_run_context(
    runtime: V2Runtime,
    caller: CallerIdentity,
    *,
    trace_id: str,
    page_context: dict[str, Any] | None,
    chat_quota: dict[str, Any] | None,
) -> RunContext:
    ctx = RunContext.from_caller(
        caller,
        trace_id=trace_id,
        page_context=page_context,
        chat_quota=chat_quota,
    )
    return await runtime.enrich_run_context(caller, ctx)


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
    trace = _build_turn_trace(
        caller, kind=kind, message_preview=message_preview, hitl_decision=hitl_decision
    )
    run_context = await _prepare_run_context(
        runtime,
        caller,
        trace_id=trace.trace_id,
        page_context=page_context,
        chat_quota=chat_quota,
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
            with session_scope(_provider_session_key(caller)), turn_tool_dedup_scope():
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
        await runtime.on_run_succeeded(caller, run_context)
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
