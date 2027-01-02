"""FastAPI Agent Protocol subset routes (`/v1/threads/*`, `/v1/runs/*`, ADR-0041)."""

from __future__ import annotations

import json
import re
from collections.abc import AsyncIterator
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from agent.api.authentication import verify_assertion_claims
from agent.scheduling.delegation_store import save_background_delegation
from agent.v2.memory import (
    VALID_MEMORY_NAMESPACES,
    MemoryNamespace,
    UserMemoryStore,
)
from agent.v2.runs.manager import RunManager
from agent.v2.runs.models import (
    ActiveRunConflictError,
    CreateRunRequest,
    InvalidEditActionError,
    ResumeRunRequest,
    RewindThreadRequest,
    RunEventRecord,
    RunNotFoundError,
    RunRecord,
    StaleProposalError,
    ThreadMessagesResponse,
)
from agent.v2.state import CallerIdentity

runs_router = APIRouter(prefix="/v1", tags=["v1-runs"])

_THREAD_ID_RE = re.compile(r"^u(\d+):c(\d+)$")


def parse_thread_id(thread_id: str) -> tuple[int, int]:
    """Parse canonical `u{uid}:c{conversation_id}` thread keys."""
    match = _THREAD_ID_RE.match(thread_id.strip())
    if not match:
        raise HTTPException(status_code=400, detail="无效的 thread_id 格式")
    return int(match.group(1)), int(match.group(2))


def _authenticate_caller(request: Request, conversation_id: int = 0) -> CallerIdentity:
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


def _authenticate_thread_owner(request: Request, thread_id: str) -> CallerIdentity:
    owner_uid, conversation_id = parse_thread_id(thread_id)
    caller = _authenticate_caller(request, conversation_id=conversation_id)
    if caller.uid != owner_uid:
        raise HTTPException(status_code=403, detail="无权访问该会话线程")
    return caller


def _get_run_manager(request: Request) -> RunManager:
    manager = getattr(request.app.state, "run_manager", None)
    if isinstance(manager, RunManager):
        return manager
    runtime = getattr(request.app.state, "v2_runtime", None)
    run_manager = getattr(runtime, "run_manager", None) if runtime is not None else None
    if isinstance(run_manager, RunManager):
        return run_manager
    raise HTTPException(status_code=503, detail="Run 运行时未初始化")


async def _require_owned_run(
    manager: RunManager,
    run_id: str,
    caller: CallerIdentity,
) -> RunRecord:
    run = await manager.store.get_run(run_id)
    if run is None:
        raise HTTPException(status_code=404, detail="未找到对应的 run")
    if run.owner_uid != caller.uid:
        raise HTTPException(status_code=403, detail="无权访问该 run")
    return run


def _format_sse_event(ev: RunEventRecord) -> str:
    data = json.dumps(ev.payload, ensure_ascii=False, separators=(",", ":"))
    return f"id: {ev.seq}\nevent: {ev.event_type}\ndata: {data}\n\n"


def _resolve_after_seq(query_after: int, request: Request) -> int:
    if query_after > 0:
        return query_after
    last_id = (request.headers.get("Last-Event-ID") or "").strip()
    if last_id.isdigit():
        return int(last_id)
    return 0


@runs_router.post("/threads/{thread_id}/runs", status_code=202)
async def create_thread_run(
    thread_id: str,
    body: CreateRunRequest,
    request: Request,
) -> dict[str, Any]:
    caller = _authenticate_thread_owner(request, thread_id)
    manager = _get_run_manager(request)
    try:
        run, created = await manager.create_chat_run(caller, body)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    except ActiveRunConflictError as exc:
        if exc.thread_id == "global_slots":
            raise HTTPException(status_code=429, detail="当前并发对话已满，请稍后再试。") from None
        raise HTTPException(
            status_code=409,
            detail="当前会话已有正在执行的 run，请等待完成或取消后再发送。",
        ) from None
    return {"created": created, "run": run.model_dump(mode="json")}


@runs_router.get("/runs/{run_id}")
async def get_run_status(run_id: str, request: Request) -> dict[str, Any]:
    caller = _authenticate_caller(request)
    manager = _get_run_manager(request)
    run = await _require_owned_run(manager, run_id, caller)
    return run.model_dump(mode="json")


@runs_router.get("/runs/{run_id}/events")
async def stream_run_events(
    run_id: str,
    request: Request,
    after: int = Query(default=0, ge=0),
) -> StreamingResponse:
    caller = _authenticate_caller(request)
    manager = _get_run_manager(request)
    await _require_owned_run(manager, run_id, caller)
    after_seq = _resolve_after_seq(after, request)

    async def _event_stream() -> AsyncIterator[str]:
        async for ev in manager.subscribe(run_id, after_seq=after_seq):
            yield _format_sse_event(ev)

    return StreamingResponse(
        _event_stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@runs_router.post("/runs/{run_id}/cancel")
async def cancel_run(run_id: str, request: Request) -> dict[str, Any]:
    caller = _authenticate_caller(request)
    manager = _get_run_manager(request)
    await _require_owned_run(manager, run_id, caller)
    try:
        updated = await manager.cancel_run(run_id, wait_timeout=2.0)
    except RunNotFoundError:
        raise HTTPException(status_code=404, detail="未找到对应的 run") from None
    return updated.model_dump(mode="json")


@runs_router.post("/runs/{run_id}/resume", status_code=202)
async def resume_run(
    run_id: str,
    body: ResumeRunRequest,
    request: Request,
) -> dict[str, Any]:
    caller = _authenticate_caller(request)
    manager = _get_run_manager(request)
    parent = await _require_owned_run(manager, run_id, caller)
    _, conversation_id = parse_thread_id(parent.thread_id)
    scoped_caller = CallerIdentity(
        uid=caller.uid,
        role=caller.role,
        delegation_token=caller.delegation_token,
        conversation_id=conversation_id,
    )
    try:
        resumed = await manager.resume_run(run_id, scoped_caller, body)
    except RunNotFoundError:
        raise HTTPException(status_code=404, detail="未找到对应的 run") from None
    except InvalidEditActionError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    except StaleProposalError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    except ActiveRunConflictError as exc:
        if exc.thread_id == "global_slots":
            raise HTTPException(status_code=429, detail="当前并发对话已满，请稍后再试。") from None
        raise HTTPException(
            status_code=409,
            detail="当前会话已有正在执行的 run。",
        ) from None
    return {"run": resumed.model_dump(mode="json")}


@runs_router.get("/threads/{thread_id}/messages")
async def list_thread_messages(
    thread_id: str,
    request: Request,
    before: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
) -> dict[str, Any]:
    _authenticate_thread_owner(request, thread_id)
    manager = _get_run_manager(request)
    messages, has_more = await manager.store.list_messages(
        thread_id,
        before_message_id=before,
        limit=limit,
    )
    resp = ThreadMessagesResponse(thread_id=thread_id, messages=messages, has_more=has_more)
    return resp.model_dump(mode="json")


@runs_router.post("/threads/{thread_id}/rewind")
async def rewind_thread(
    thread_id: str,
    body: RewindThreadRequest,
    request: Request,
) -> dict[str, Any]:
    caller = _authenticate_thread_owner(request, thread_id)
    manager = _get_run_manager(request)
    try:
        return await manager.rewind_thread(
            caller,
            body.before_message_id,
            client_turn_id=body.client_turn_id,
        )
    except ActiveRunConflictError:
        raise HTTPException(
            status_code=409,
            detail="当前会话有正在执行的 run，无法回溯。",
        ) from None


@runs_router.delete("/threads/{thread_id}")
async def delete_thread(thread_id: str, request: Request) -> dict[str, bool]:
    _authenticate_thread_owner(request, thread_id)
    manager = _get_run_manager(request)
    await manager.delete_thread(thread_id)
    return {"deleted": True}


class UpsertMemoryRequest(BaseModel):
    namespace: MemoryNamespace = "preference"
    mem_key: str = Field(..., min_length=1, max_length=64)
    content: str = Field(..., min_length=1, max_length=220)


def _get_user_memory_store(request: Request) -> UserMemoryStore:
    runtime = getattr(request.app.state, "v2_runtime", None)
    store = getattr(runtime, "user_memory_store", None) if runtime is not None else None
    if store is None:
        raise HTTPException(status_code=503, detail="长期记忆存储未启用")
    return store  # type: ignore[no-any-return]


@runs_router.get("/memories")
async def list_user_memories(
    request: Request,
    namespace: str | None = Query(default=None),
) -> dict[str, Any]:
    caller = _authenticate_caller(request)
    if not caller.role.is_authenticated or caller.uid <= 0:
        raise HTTPException(status_code=403, detail="访客不支持长期记忆管理")
    ns_filter: MemoryNamespace | None = None
    if namespace:
        cleaned = namespace.strip().lower()
        if cleaned not in VALID_MEMORY_NAMESPACES:
            raise HTTPException(status_code=400, detail="无效的记忆分类")
        ns_filter = cleaned  # type: ignore[assignment]
    store = _get_user_memory_store(request)
    items = await store.list_for_user(caller.uid, namespace=ns_filter)
    return {"items": [item.model_dump(mode="json") for item in items]}


@runs_router.put("/memories")
async def upsert_user_memory(
    body: UpsertMemoryRequest,
    request: Request,
) -> dict[str, Any]:
    caller = _authenticate_caller(request)
    if not caller.role.is_authenticated or caller.uid <= 0:
        raise HTTPException(status_code=403, detail="访客不支持长期记忆管理")
    store = _get_user_memory_store(request)
    try:
        saved = await store.upsert(
            caller.uid,
            namespace=body.namespace,
            mem_key=body.mem_key,
            content=body.content,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    return {"item": saved.model_dump(mode="json")}


@runs_router.delete("/memories/{namespace}/{mem_key}")
async def delete_user_memory(
    namespace: str,
    mem_key: str,
    request: Request,
) -> dict[str, Any]:
    caller = _authenticate_caller(request)
    if not caller.role.is_authenticated or caller.uid <= 0:
        raise HTTPException(status_code=403, detail="访客不支持长期记忆管理")
    cleaned_ns = namespace.strip().lower()
    if cleaned_ns not in VALID_MEMORY_NAMESPACES:
        raise HTTPException(status_code=400, detail="无效的记忆分类")
    store = _get_user_memory_store(request)
    removed = await store.delete(
        caller.uid,
        mem_key=mem_key,
        namespace=cleaned_ns,  # type: ignore[arg-type]
    )
    return {"deleted": removed > 0, "removed": removed}
