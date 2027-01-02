"""Decoupled background RunManager with resumable event streaming and rewind (ADR-0041)."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

from langchain_core.messages import AIMessage, AnyMessage, RemoveMessage, ToolMessage
from langchain_core.runnables import RunnableConfig
from langgraph.types import StreamMode

from agent.v2.canary import CanaryStreamGuard
from agent.v2.graph import (
    build_abandoned_tool_messages,
    build_hitl_resume_command,
    count_interrupt_actions,
    find_dangling_tool_calls,
    format_interrupt_proposal,
    resolve_recursion_limit,
)
from agent.v2.grounding import (
    ArticleExistsFn,
    extract_page_article_ids,
    extract_verified_article_ids,
    find_unverified_article_ids,
    format_dead_link_notice,
    verify_unverified_article_links,
)
from agent.v2.media import build_multimodal_user_content, validate_image_data_uris
from agent.v2.middleware import build_stable_turn_message, turn_tool_dedup_scope
from agent.v2.policy import ApprovalPolicy
from agent.v2.runs.models import (
    ActiveRunConflictError,
    ActorKind,
    CreateRunRequest,
    InvalidEditActionError,
    MessagePart,
    MultitaskStrategy,
    ResumeRunRequest,
    RunEventRecord,
    RunNotFoundError,
    RunRecord,
    RunStatus,
    RunTrigger,
    StaleProposalError,
    ThreadMessage,
    utc_now_iso,
)
from agent.v2.runs.store import RunStore
from agent.v2.state import CallerIdentity, RunContext
from agent.v2.trace import TurnTrace, record_v2_trace
from config.settings import settings
from models.session import session_scope

logger = logging.getLogger(__name__)

_TOKEN_FLUSH_CHARS = 64
_TOKEN_FLUSH_INTERVAL_S = 0.12
_SUBSCRIBER_QUEUE_MAX = 2048

# Target/authority fields locked against tampering during HITL `edit` resume decisions.
_LOCKED_EDIT_FIELDS: frozenset[str] = frozenset({
    "ids",
    "id",
    "user_id",
    "article_id",
    "article_ids",
    "comment_id",
    "target_id",
    "todo_id",
    "folder_id",
    "image_id",
    "image_ids",
    "schedule_id",
    "device_id",
    "announcement_id",
    "notification_id",
    "job_id",
    "reference_ids",
    "resource",
    "action",
    "role",
    "command_type",
    "pin",
    "pinned",
    "state",
    "storage",
    "duration",
    "duration_hours",
    "model",
    "size",
    "quality",
    "folder",
    "include_important",
    "include_unread",
    "older_than_days",
    "action_kind",
    "cron",
    "run_at",
    "level",
    "tag_level",
})


def _extract_first_pending_action(raw_interrupt: Any) -> dict[str, Any] | None:
    if not isinstance(raw_interrupt, dict):
        return None
    for key in ("action_requests", "items"):
        seq = raw_interrupt.get(key)
        if isinstance(seq, list) and seq and isinstance(seq[0], dict):
            item = seq[0]
            name = str(item.get("name") or item.get("tool") or "").strip()
            args = item.get("args")
            if name and isinstance(args, dict):
                return {"name": name, "args": args}
    return None


def validate_edited_action(raw_interrupt: Any, edited_action: Any) -> dict[str, Any]:
    """Ensure HITL `edit` preserves the pending tool name and all locked target/authority args."""
    if not isinstance(edited_action, dict):
        raise InvalidEditActionError("edit 决策必须提供合法的 edited_action 对象。")
    if count_interrupt_actions(raw_interrupt) > 1:
        raise InvalidEditActionError("多动作挂起中断不支持单条 edit 决策，请全部批准或拒绝。")
    pending = _extract_first_pending_action(raw_interrupt)
    if pending is None:
        raise InvalidEditActionError("当前挂起中断缺少可校验的原始待审批动作，拒绝 edit。")
    new_name = str(edited_action.get("name") or "").strip()
    if new_name != pending["name"]:
        raise InvalidEditActionError("edit 决策不允许更改待审批工具名称。")
    new_args = edited_action.get("args")
    if not isinstance(new_args, dict):
        raise InvalidEditActionError("edit 决策的 args 必须为对象。")
    orig_args: dict[str, Any] = pending["args"]
    for key in _LOCKED_EDIT_FIELDS:
        if key in orig_args and new_args.get(key) != orig_args[key]:
            raise InvalidEditActionError(f"edit 决策不允许修改锁定目标字段 `{key}`。")
        if key not in orig_args and key in new_args:
            raise InvalidEditActionError(f"edit 决策不允许注入锁定字段 `{key}`。")
    return {"name": new_name, "args": dict(new_args)}


async def _load_pending_interrupt(graph: Any, thread_id: str) -> Any:
    aget_state = getattr(graph, "aget_state", None)
    if not callable(aget_state):
        return None
    try:
        snapshot = await aget_state(_build_run_config(thread_id))
        for task in getattr(snapshot, "tasks", None) or ():
            interrupts = getattr(task, "interrupts", None) or ()
            if interrupts:
                return getattr(interrupts[0], "value", None)
    except Exception:  # noqa: BLE001
        return None
    return None


async def _verify_pending_proposal(
    graph: Any,
    thread_id: str,
    expected_proposal_id: str,
) -> Any:
    """Bind resume execution to the live checkpoint interrupt (prevents TOCTOU replay)."""
    raw_interrupt = await _load_pending_interrupt(graph, thread_id)
    if not callable(getattr(graph, "aget_state", None)):
        return raw_interrupt
    if raw_interrupt is None:
        raise StaleProposalError("当前会话已无待处理的挂起审批，该确认卡片已失效。")
    live_proposal = format_interrupt_proposal(raw_interrupt)
    live_id = str(live_proposal.get("proposal_id") or "")
    if live_id and live_id != expected_proposal_id:
        raise StaleProposalError("待审批内容已变更或已过期，请刷新后重试。")
    return raw_interrupt


class RunSettler(Protocol):
    """Idempotent settlement callback invoked once a run reaches a terminal state."""

    async def settle(
        self,
        run: RunRecord,
        *,
        outcome: Literal["commit", "refund"],
        preview: str = "",
    ) -> None: ...


class SlotAcquirer(Protocol):
    """Minimal slot pool interface for global concurrency protection."""

    def try_acquire(self) -> Any: ...


GraphBuilder = Callable[[CallerIdentity], Any]
ContextEnricher = Callable[[CallerIdentity, RunContext], Awaitable[RunContext]]
RunSucceededHook = Callable[[CallerIdentity, RunContext], Awaitable[None]]


@dataclass
class _RunExecutionState:
    reply_chunks: list[str] = field(default_factory=list)
    client_actions: list[dict[str, Any]] = field(default_factory=list)
    last_ai_messages: list[AnyMessage] = field(default_factory=list)
    verified_article_ids: set[int] = field(default_factory=set)
    proposal: dict[str, Any] | None = None
    interrupted: bool = False
    token_buf: list[str] = field(default_factory=list)
    last_token_flush: float = field(default_factory=time.monotonic)
    canary_guard: CanaryStreamGuard = field(default_factory=CanaryStreamGuard)


def _new_run_id() -> str:
    return f"run_{uuid.uuid4().hex[:20]}"


def _new_message_id() -> str:
    return f"msg_{uuid.uuid4().hex[:16]}"


def _build_run_config(thread_id: str) -> RunnableConfig:
    return {
        "configurable": {"thread_id": thread_id},
        "recursion_limit": resolve_recursion_limit(),
    }


async def _close_iterator(aiter: Any) -> None:
    aclose = getattr(aiter, "aclose", None)
    if callable(aclose):
        with contextlib.suppress(BaseException):
            await aclose()


async def _next_bounded(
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


async def _heal_dangling_if_needed(
    graph: Any,
    config: RunnableConfig,
    graph_input: Any,
) -> Any:
    if not isinstance(graph_input, dict) or not isinstance(graph_input.get("messages"), list):
        return graph_input
    aget_state = getattr(graph, "aget_state", None)
    if not callable(aget_state):
        return graph_input
    try:
        snapshot = await aget_state(config)
    except Exception:  # noqa: BLE001
        return graph_input
    values = getattr(snapshot, "values", None)
    existing = values.get("messages", []) if isinstance(values, dict) else []
    dangling = find_dangling_tool_calls(existing)
    if not dangling:
        return graph_input
    repair = build_abandoned_tool_messages(dangling)
    return {**graph_input, "messages": [*repair, *graph_input["messages"]]}


def _extract_tool_node_events(
    node_update: dict[str, Any],
    exec_state: _RunExecutionState,
) -> list[tuple[str, dict[str, Any]]]:
    events: list[tuple[str, dict[str, Any]]] = []
    for msg in node_update.get("messages", []):
        if not isinstance(msg, ToolMessage):
            continue
        if isinstance(msg.content, str) and msg.content:
            exec_state.verified_article_ids.update(extract_verified_article_ids(msg.content))
        events.append(
            ("tool_end", {"call_id": msg.tool_call_id, "tool": msg.name, "status": msg.status})
        )
        action = msg.artifact.get("client_action") if isinstance(msg.artifact, dict) else None
        if isinstance(action, dict):
            exec_state.client_actions.append(action)
            events.append(("client_action", action))
    for action in node_update.get("client_actions", []):
        if isinstance(action, dict):
            exec_state.client_actions.append(action)
            events.append(("client_action", action))
    return events


def _extract_update_events(
    data: dict[str, Any],
    exec_state: _RunExecutionState,
) -> list[tuple[str, dict[str, Any]]]:
    if "__interrupt__" in data:
        interrupts = data["__interrupt__"]
        raw = interrupts[0].value if interrupts else {}
        proposal = format_interrupt_proposal(raw, messages=exec_state.last_ai_messages)
        if not proposal.get("proposal_id"):
            proposal["proposal_id"] = f"prop_{uuid.uuid4().hex[:16]}"
        exec_state.proposal = proposal
        exec_state.interrupted = True
        return [("approval_request", proposal)]

    events: list[tuple[str, dict[str, Any]]] = []
    agent_update = data.get("agent") or data.get("model")
    if isinstance(agent_update, dict):
        for msg in agent_update.get("messages", []):
            if isinstance(msg, AIMessage):
                exec_state.last_ai_messages.append(msg)
            for call in getattr(msg, "tool_calls", []) or []:
                events.append(
                    ("tool_start", {"call_id": call.get("id"), "tool": call.get("name")})
                )
    for node_name in (
        "tools",
        "approval",
        "HumanInTheLoopMiddleware.after_model",
        "ToolCallLimitMiddleware.after_model",
    ):
        node_update = data.get(node_name)
        if isinstance(node_update, dict):
            events.extend(_extract_tool_node_events(node_update, exec_state))
    return events


def _build_assistant_parts(exec_state: _RunExecutionState) -> list[MessagePart]:
    parts: list[MessagePart] = []
    reply = "".join(exec_state.reply_chunks).strip()
    if reply:
        parts.append(MessagePart(type="text", text=reply))
    for action in exec_state.client_actions:
        parts.append(MessagePart(type="client_action", data=action))
    if exec_state.proposal is not None:
        parts.append(MessagePart(type="approval_card", data=exec_state.proposal))
    return parts


def _collect_checkpoint_ids_from(
    messages: list[AnyMessage],
    target_id: str,
) -> list[str]:
    start_idx = -1
    for idx, msg in enumerate(messages):
        if getattr(msg, "id", None) == target_id:
            start_idx = idx
            break
    if start_idx < 0:
        return []
    return [
        str(msg_id)
        for msg in messages[start_idx:]
        if (msg_id := getattr(msg, "id", None))
    ]


class RunManager:
    """Owns decoupled background execution, event fan-out, cancellation, and rewind."""

    def __init__(
        self,
        *,
        store: RunStore,
        graph_builder: GraphBuilder,
        checkpointer: Any = None,
        slot_pool: SlotAcquirer | None = None,
        settler: RunSettler | None = None,
        context_enricher: ContextEnricher | None = None,
        on_run_succeeded: RunSucceededHook | None = None,
        article_exists_check: ArticleExistsFn | None = None,
    ) -> None:
        self.store = store
        self._graph_builder = graph_builder
        self._checkpointer = checkpointer
        self._slot_pool = slot_pool
        self._settler = settler
        self._context_enricher = context_enricher
        self._on_run_succeeded = on_run_succeeded
        self._article_exists_check = article_exists_check
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._cancel_flags: dict[str, asyncio.Event] = {}
        self._subscribers: dict[str, set[asyncio.Queue[RunEventRecord | None]]] = {}

    async def _emit(
        self,
        run_id: str,
        event_type: str,
        payload: dict[str, Any],
    ) -> RunEventRecord:
        ev = await self.store.append_event(run_id, event_type, payload)
        for queue in list(self._subscribers.get(run_id, ())):
            with contextlib.suppress(asyncio.QueueFull):
                queue.put_nowait(ev)
        return ev

    def _close_subscribers(self, run_id: str) -> None:
        for queue in list(self._subscribers.get(run_id, ())):
            if queue.full():
                with contextlib.suppress(asyncio.QueueEmpty):
                    queue.get_nowait()
            with contextlib.suppress(asyncio.QueueFull):
                queue.put_nowait(None)

    async def _flush_tokens(self, run_id: str, exec_state: _RunExecutionState) -> None:
        if not exec_state.token_buf:
            return
        text = "".join(exec_state.token_buf)
        exec_state.token_buf.clear()
        exec_state.last_token_flush = time.monotonic()
        await self._emit(run_id, "token", {"text": text})

    async def _handle_stream_item(
        self,
        run_id: str,
        item: Any,
        trace: TurnTrace,
        exec_state: _RunExecutionState,
    ) -> None:
        if not isinstance(item, tuple) or len(item) != 2:
            return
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
                safe_text, tripped = exec_state.canary_guard.feed(chunk.content)
                if tripped:
                    logger.warning(
                        "[v2.canary] prompt leak intercepted run=%s thread=%s uid=%s",
                        run_id,
                        trace.thread_id,
                        trace.uid,
                    )
                    trace.redaction_count += 1
                    trace.redaction_rules.add("prompt_canary")
                if not safe_text:
                    return
                exec_state.reply_chunks.append(safe_text)
                exec_state.token_buf.append(safe_text)
                trace.mark_token(safe_text)
                buffered_len = sum(len(s) for s in exec_state.token_buf)
                elapsed = time.monotonic() - exec_state.last_token_flush
                should_flush = (
                    tripped
                    or buffered_len >= _TOKEN_FLUSH_CHARS
                    or elapsed >= _TOKEN_FLUSH_INTERVAL_S
                )
                if should_flush:
                    await self._flush_tokens(run_id, exec_state)
            return
        if mode == "updates" and isinstance(data, dict):
            await self._flush_tokens(run_id, exec_state)
            trace.record_update(data)
            for ev_type, payload in _extract_update_events(data, exec_state):
                await self._emit(run_id, ev_type, payload)

    async def _settle(
        self,
        run: RunRecord,
        *,
        outcome: Literal["commit", "refund"],
        preview: str = "",
    ) -> None:
        if self._settler is None:
            return
        try:
            await self._settler.settle(run, outcome=outcome, preview=preview)
        except Exception:  # noqa: BLE001
            logger.warning("[v2.runs] settlement callback failed for run=%s", run.run_id)

    async def _finalize_success_or_interrupt(
        self,
        run: RunRecord,
        exec_state: _RunExecutionState,
        trace: TurnTrace,
    ) -> None:
        tail = exec_state.canary_guard.flush()
        if tail:
            exec_state.reply_chunks.append(tail)
            exec_state.token_buf.append(tail)
            trace.mark_token(tail)
        await self._flush_tokens(run.run_id, exec_state)
        if not exec_state.interrupted:
            raw_reply = "".join(exec_state.reply_chunks)
            unverified = find_unverified_article_ids(raw_reply, exec_state.verified_article_ids)
            if unverified:
                if self._article_exists_check is not None:
                    missing = await verify_unverified_article_links(
                        unverified, self._article_exists_check
                    )
                    if missing:
                        trace.unverified_article_links = missing
                        logger.warning(
                            "[v2.grounding] dead article link(s) %s run=%s thread=%s",
                            missing,
                            run.run_id,
                            trace.thread_id,
                        )
                        notice = format_dead_link_notice(missing)
                        exec_state.reply_chunks.append(notice)
                        trace.mark_token(notice)
                        await self._emit(run.run_id, "token", {"text": notice})
                else:
                    trace.unverified_article_links = unverified
        parts = _build_assistant_parts(exec_state)
        if parts:
            await self.store.append_message(
                ThreadMessage(
                    message_id=_new_message_id(),
                    thread_id=run.thread_id,
                    run_id=run.run_id,
                    role="assistant",
                    parts=parts,
                )
            )
        usage: dict[str, Any] = {
            "input_tokens": trace.input_tokens,
            "output_tokens": trace.output_tokens,
            "cache_read_tokens": trace.cache_read_tokens,
            "rounds": trace.rounds,
        }
        if isinstance(run.usage, dict) and "approval_policy" in run.usage:
            usage["approval_policy"] = run.usage["approval_policy"]
        finished = utc_now_iso()
        if exec_state.interrupted and exec_state.proposal is not None:
            updated = await self.store.update_run(
                run.run_id,
                status=RunStatus.INTERRUPTED,
                proposal_id=str(exec_state.proposal.get("proposal_id") or ""),
                usage=usage,
                finished_at=finished,
            )
            await self._settle(updated or run, outcome="commit")
            return
        reply = "".join(exec_state.reply_chunks)
        await self._emit(run.run_id, "done", {"reply": reply})
        updated = await self.store.update_run(
            run.run_id,
            status=RunStatus.SUCCEEDED,
            usage=usage,
            finished_at=finished,
        )
        await self._settle(updated or run, outcome="commit", preview=reply)

    async def _finalize_cancelled(self, run: RunRecord, trace: TurnTrace) -> None:
        trace.status = "cancelled"
        updated = await self.store.update_run(
            run.run_id,
            status=RunStatus.CANCELLED,
            finished_at=utc_now_iso(),
        )
        await self._emit(run.run_id, "cancelled", {"run_id": run.run_id})
        await self._settle(updated or run, outcome="refund")

    async def _finalize_error(
        self,
        run: RunRecord,
        exc: Exception,
        trace: TurnTrace,
    ) -> None:
        trace.status = "error"
        trace.error = f"{type(exc).__name__}: {exc}"[:300]
        code = "TimeoutError" if isinstance(exc, TimeoutError) else type(exc).__name__
        message = (
            "响应超时，请稍后重试。"
            if isinstance(exc, TimeoutError)
            else "处理请求时发生异常，请稍后重试。"
        )
        updated = await self.store.update_run(
            run.run_id,
            status=RunStatus.FAILED,
            error_code=code,
            error_message=message,
            finished_at=utc_now_iso(),
        )
        await self._emit(
            run.run_id,
            "error",
            {"code": code, "message": message, "trace_id": trace.trace_id},
        )
        await self._settle(updated or run, outcome="refund")

    async def _execute_run(
        self,
        run: RunRecord,
        caller: CallerIdentity,
        graph_input: Any,
        *,
        message_preview: str,
        hitl_decision: str | None,
        slot_lease: Any,
        cancel_flag: asyncio.Event,
        page_context: dict[str, Any] | None = None,
        chat_quota: dict[str, Any] | None = None,
        approval_policy: ApprovalPolicy | None = None,
    ) -> None:
        trace = TurnTrace(
            thread_id=run.thread_id,
            uid=caller.uid,
            role=caller.role.value,
            conversation_id=caller.conversation_id,
            kind=run.trigger.value,
            message_preview=message_preview,
            model=settings.active_llm_model,
            hitl_decision=hitl_decision,
        )
        exec_state = _RunExecutionState()
        exec_state.verified_article_ids.update(extract_page_article_ids(page_context))
        exec_state.verified_article_ids.update(extract_verified_article_ids(message_preview))
        aiter: Any = None
        stream_modes: list[StreamMode] = ["messages", "updates"]
        idle_timeout = float(settings.stream_idle_timeout)
        total_deadline = time.monotonic() + float(settings.stream_total_timeout)

        try:
            await self.store.update_run(
                run.run_id,
                status=RunStatus.RUNNING,
                started_at=utc_now_iso(),
            )
            await self._emit(
                run.run_id,
                "accepted",
                {"run_id": run.run_id, "thread_id": run.thread_id, "trace_id": trace.trace_id},
            )
            graph = self._graph_builder(caller)
            config = _build_run_config(run.thread_id)
            effective_input = await _heal_dangling_if_needed(graph, config, graph_input)
            run_context = RunContext.from_caller(
                caller,
                trace_id=trace.trace_id,
                actor_kind=run.actor_kind.value,
                page_context=page_context,
                chat_quota=chat_quota,
                approval_policy=approval_policy,
                query_preview=message_preview,
            )
            if self._context_enricher is not None:
                run_context = await self._context_enricher(caller, run_context)
            session_raw = f"saudade-v2:{caller.uid}:{caller.role.value}:{caller.conversation_id}"
            session_key = hashlib.sha256(session_raw.encode("utf-8")).hexdigest()
            with session_scope(session_key), turn_tool_dedup_scope():
                aiter = graph.astream(
                    effective_input,
                    config=config,
                    context=run_context,
                    stream_mode=stream_modes,
                ).__aiter__()
                while not cancel_flag.is_set():
                    has_item, item = await _next_bounded(
                        aiter, idle_timeout=idle_timeout, total_deadline=total_deadline
                    )
                    if not has_item:
                        break
                    await self._handle_stream_item(run.run_id, item, trace, exec_state)
            if cancel_flag.is_set():
                await self._finalize_cancelled(run, trace)
            else:
                await self._finalize_success_or_interrupt(run, exec_state, trace)
                if self._on_run_succeeded is not None and not exec_state.interrupted:
                    await self._on_run_succeeded(caller, run_context)
        except asyncio.CancelledError:
            await self._finalize_cancelled(run, trace)
        except Exception as exc:  # noqa: BLE001
            logger.exception("[v2.runs] run=%s failed", run.run_id)
            await self._finalize_error(run, exc, trace)
        finally:
            await _close_iterator(aiter)
            self._close_subscribers(run.run_id)
            self._cancel_flags.pop(run.run_id, None)
            if slot_lease is not None:
                slot_lease.release()
            try:
                await record_v2_trace(trace)
            finally:
                self._tasks.pop(run.run_id, None)

    def _acquire_slot(self) -> Any:
        if self._slot_pool is None:
            return None
        lease = self._slot_pool.try_acquire()
        if lease is None:
            raise ActiveRunConflictError("global_slots", "")
        return lease

    async def _maybe_interrupt_active(
        self,
        thread_id: str,
        strategy: MultitaskStrategy,
    ) -> None:
        if strategy is not MultitaskStrategy.INTERRUPT:
            return
        active = await self.store.get_active_run(thread_id)
        if active is not None:
            await self.cancel_run(active.run_id, wait_timeout=3.0)

    def _spawn_run_task(
        self,
        run: RunRecord,
        caller: CallerIdentity,
        graph_input: Any,
        *,
        message_preview: str,
        hitl_decision: str | None = None,
        slot_lease: Any = None,
        page_context: dict[str, Any] | None = None,
        chat_quota: dict[str, Any] | None = None,
        approval_policy: ApprovalPolicy | None = None,
    ) -> None:
        cancel_flag = asyncio.Event()
        self._cancel_flags[run.run_id] = cancel_flag
        task = asyncio.create_task(
            self._execute_run(
                run,
                caller,
                graph_input,
                message_preview=message_preview,
                hitl_decision=hitl_decision,
                slot_lease=slot_lease,
                cancel_flag=cancel_flag,
                page_context=page_context,
                chat_quota=chat_quota,
                approval_policy=approval_policy,
            ),
            name=f"agent-run-{run.run_id}",
        )
        self._tasks[run.run_id] = task

    async def create_chat_run(
        self,
        caller: CallerIdentity,
        req: CreateRunRequest,
        *,
        actor_kind: ActorKind = ActorKind.USER,
        trigger: RunTrigger = RunTrigger.CHAT,
    ) -> tuple[RunRecord, bool]:
        validated_images = validate_image_data_uris(req.images)
        await self._maybe_interrupt_active(caller.thread_id, req.multitask_strategy)
        policy = ApprovalPolicy.from_mapping(req.approval_policy)
        candidate = RunRecord(
            run_id=_new_run_id(),
            thread_id=caller.thread_id,
            owner_uid=caller.uid,
            actor_kind=actor_kind,
            trigger=trigger,
            status=RunStatus.QUEUED,
            client_turn_id=req.client_turn_id,
            usage={"approval_policy": policy.to_dict()},
        )
        slot_lease = self._acquire_slot()
        try:
            stored, created = await self.store.create_run(candidate)
        except BaseException:
            if slot_lease is not None:
                slot_lease.release()
            raise
        if not created:
            if slot_lease is not None:
                slot_lease.release()
            return stored, False

        try:
            await self.store.invalidate_interrupted_proposals(caller.thread_id)
            user_msg_id = _new_message_id()
            display_text = req.message.strip() or f"[图片 x{len(validated_images)}]"
            await self.store.append_message(
                ThreadMessage(
                    message_id=user_msg_id,
                    thread_id=caller.thread_id,
                    run_id=stored.run_id,
                    client_turn_id=req.client_turn_id,
                    role="user",
                    parts=[MessagePart(type="text", text=display_text)],
                )
            )
            user_content = build_multimodal_user_content(req.message, validated_images)
            turn_ctx = RunContext.from_caller(caller)
            turn_msg = build_stable_turn_message(
                user_content,
                turn_ctx,
                turn_id=req.client_turn_id or user_msg_id,
            ).model_copy(update={"id": user_msg_id})
            graph_input = {"messages": [turn_msg]}
            self._spawn_run_task(
                stored,
                caller,
                graph_input,
                message_preview=display_text,
                slot_lease=slot_lease,
                page_context=req.page_context,
                chat_quota=req.chat_quota,
                approval_policy=policy,
            )
        except BaseException:
            with contextlib.suppress(Exception):
                await self.store.update_run(
                    stored.run_id,
                    status=RunStatus.FAILED,
                    error_code="enqueue_failed",
                    error_message="任务入队失败，请重试。",
                    finished_at=utc_now_iso(),
                )
            if slot_lease is not None:
                slot_lease.release()
            raise
        return stored, True

    async def resume_run(
        self,
        parent_run_id: str,
        caller: CallerIdentity,
        req: ResumeRunRequest,
    ) -> RunRecord:
        parent = await self.store.get_run(parent_run_id)
        if parent is None or parent.thread_id != caller.thread_id:
            raise RunNotFoundError(parent_run_id)
        active = await self.store.get_active_run(parent.thread_id)
        if active is not None:
            raise ActiveRunConflictError(parent.thread_id, active.run_id)
        graph = self._graph_builder(caller)
        raw_interrupt = await _verify_pending_proposal(graph, parent.thread_id, req.proposal_id)
        validated_edit: dict[str, Any] | None = None
        if req.decision == "edit":
            validated_edit = validate_edited_action(raw_interrupt, req.edited_action)
        action_count = count_interrupt_actions(raw_interrupt) if raw_interrupt is not None else 1

        parent_policy = ApprovalPolicy.from_mapping(
            parent.usage.get("approval_policy") if isinstance(parent.usage, dict) else None
        )
        slot_lease = self._acquire_slot()
        claimed = False
        try:
            claimed = await self.store.claim_proposal(parent_run_id, req.proposal_id)
            if not claimed:
                raise StaleProposalError("该确认卡片已处理、已过期或 proposal_id 不匹配。")
            candidate = RunRecord(
                run_id=_new_run_id(),
                thread_id=parent.thread_id,
                owner_uid=caller.uid,
                actor_kind=parent.actor_kind,
                trigger=RunTrigger.RESUME,
                status=RunStatus.QUEUED,
                parent_run_id=parent_run_id,
                usage={"approval_policy": parent_policy.to_dict()},
            )
            stored, _ = await self.store.create_run(candidate)
        except BaseException:
            if claimed:
                with contextlib.suppress(Exception):
                    await self.store.unclaim_proposal(parent_run_id, req.proposal_id)
            if slot_lease is not None:
                slot_lease.release()
            raise
        resume_cmd = build_hitl_resume_command(
            req.decision,
            count=action_count,
            feedback=req.feedback or "",
            edited_action=validated_edit,
        )
        self._spawn_run_task(
            stored,
            caller,
            resume_cmd,
            message_preview=f"decision={req.decision}",
            hitl_decision=req.decision,
            slot_lease=slot_lease,
            approval_policy=parent_policy,
        )
        return stored

    async def cancel_run(self, run_id: str, *, wait_timeout: float = 0.0) -> RunRecord:
        rec = await self.store.get_run(run_id)
        if rec is None:
            raise RunNotFoundError(run_id)
        if rec.status.is_terminal:
            return rec
        flag = self._cancel_flags.get(run_id)
        if flag is not None:
            flag.set()
        task = self._tasks.get(run_id)
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.TimeoutError, asyncio.CancelledError):
                await asyncio.wait_for(
                    asyncio.shield(task),
                    timeout=wait_timeout if wait_timeout > 0 else 0.05,
                )
        latest = await self.store.get_run(run_id)
        if latest is not None and latest.status.is_active and (task is None or task.done()):
            updated = await self.store.update_run(
                run_id,
                status=RunStatus.CANCELLED,
                finished_at=utc_now_iso(),
            )
            await self._emit(run_id, "cancelled", {"run_id": run_id})
            await self._settle(updated or latest, outcome="refund")
            self._close_subscribers(run_id)
            self._tasks.pop(run_id, None)
            self._cancel_flags.pop(run_id, None)
            if updated is not None:
                return updated
        return latest or rec

    async def subscribe(
        self,
        run_id: str,
        *,
        after_seq: int = 0,
    ) -> AsyncIterator[RunEventRecord]:
        run = await self.store.get_run(run_id)
        if run is None:
            raise RunNotFoundError(run_id)
        queue: asyncio.Queue[RunEventRecord | None] = asyncio.Queue(maxsize=_SUBSCRIBER_QUEUE_MAX)
        self._subscribers.setdefault(run_id, set()).add(queue)
        last_seq = max(0, after_seq)
        try:
            for ev in await self.store.list_events(run_id, after_seq=last_seq):
                last_seq = max(last_seq, ev.seq)
                yield ev
            latest = await self.store.get_run(run_id)
            if latest is None or latest.status.is_terminal:
                # Drain any events committed between our initial list_events() and terminal status.
                for ev in await self.store.list_events(run_id, after_seq=last_seq):
                    last_seq = max(last_seq, ev.seq)
                    yield ev
                return
            while True:
                item = await queue.get()
                if item is None:
                    return
                if item.seq <= last_seq:
                    continue
                last_seq = item.seq
                yield item
        finally:
            subs = self._subscribers.get(run_id)
            if subs is not None:
                subs.discard(queue)
                if not subs:
                    self._subscribers.pop(run_id, None)

    async def rewind_thread(
        self,
        caller: CallerIdentity,
        before_message_id: str | None = None,
        *,
        client_turn_id: str | None = None,
    ) -> dict[str, Any]:
        active = await self.store.get_active_run(caller.thread_id)
        if active is not None:
            raise ActiveRunConflictError(caller.thread_id, active.run_id)
        await self.store.invalidate_interrupted_proposals(caller.thread_id)
        target_id = before_message_id
        if target_id is None and client_turn_id:
            target_id = await self.store.find_first_message_id_for_turn(
                caller.thread_id, client_turn_id
            )
        if target_id is None:
            return {
                "thread_id": caller.thread_id,
                "target_message_id": None,
                "removed_messages": 0,
                "removed_checkpoint_messages": 0,
            }
        removed_ids = await self.store.delete_messages_from(caller.thread_id, target_id)
        checkpoint_removed = 0
        graph = self._graph_builder(caller)
        config = _build_run_config(caller.thread_id)
        aget_state = getattr(graph, "aget_state", None)
        aupdate_state = getattr(graph, "aupdate_state", None)
        if callable(aget_state) and callable(aupdate_state):
            snapshot = await aget_state(config)
            values = getattr(snapshot, "values", None)
            existing = list(values.get("messages", [])) if isinstance(values, dict) else []
            ckpt_ids = _collect_checkpoint_ids_from(existing, target_id)
            if ckpt_ids:
                await aupdate_state(
                    config,
                    {"messages": [RemoveMessage(id=mid) for mid in ckpt_ids]},
                )
                checkpoint_removed = len(ckpt_ids)
        return {
            "thread_id": caller.thread_id,
            "target_message_id": target_id,
            "removed_messages": len(removed_ids),
            "removed_checkpoint_messages": checkpoint_removed,
        }

    async def delete_thread(self, thread_id: str) -> None:
        active = await self.store.get_active_run(thread_id)
        if active is not None:
            await self.cancel_run(active.run_id, wait_timeout=2.0)
        await self.store.delete_thread(thread_id)
        if self._checkpointer is not None:
            adelete = getattr(self._checkpointer, "adelete_thread", None)
            if callable(adelete):
                await adelete(thread_id)
            else:
                delete_sync = getattr(self._checkpointer, "delete_thread", None)
                if callable(delete_sync):
                    delete_sync(thread_id)

    async def aclose(self) -> None:
        tasks = list(self._tasks.values())
        for flag in self._cancel_flags.values():
            flag.set()
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(
                    asyncio.gather(*tasks, return_exceptions=True),
                    timeout=15.0,
                )
        aclose_settler = getattr(self._settler, "aclose", None)
        if callable(aclose_settler):
            with contextlib.suppress(Exception):
                await aclose_settler()
