"""Clean FastAPI SSE routes for Saudade Agent v2 (`/v2/chat/*` & `/internal/v1/rag/events`)."""

from __future__ import annotations

import logging
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import StreamingResponse
from langchain_core.messages import AnyMessage, HumanMessage, RemoveMessage
from langgraph.types import Command
from pydantic import BaseModel, Field, model_validator

from agent.api.authentication import verify_checkpoint_claims
from agent.v2.extensions.scheduler import extract_schedule_items
from agent.v2.media import build_multimodal_user_content, validate_image_data_uris
from agent.v2.middleware import build_stable_turn_message
from agent.v2.rag_sync import RagWebhookEvent, handle_rag_event, verify_signature
from agent.v2.runtime import (
    ChatSlotPool as ChatSlotPool,
)
from agent.v2.runtime import (
    SlotLease as SlotLease,
)
from agent.v2.runtime import (
    ThreadLease as ThreadLease,
)
from agent.v2.runtime import (
    ThreadRunGuard as ThreadRunGuard,
)
from agent.v2.runtime import (
    V2Runtime as V2Runtime,
)
from agent.v2.runtime import (
    _acquire_chat_slot as _acquire_chat_slot,
)
from agent.v2.runtime import (
    _authenticate,
)
from agent.v2.runtime import (
    _build_run_config as _build_run_config,
)
from agent.v2.runtime import (
    _build_turn_graph as _build_turn_graph,
)
from agent.v2.runtime import (
    _provider_session_key as _provider_session_key,
)
from agent.v2.runtime import (
    get_runtime as get_runtime,
)
from agent.v2.state import CallerIdentity, Role, RunContext
from agent.v2.streaming import (
    _extract_interrupt_proposal,
    _start_sse_response,
)
from agent.v2.streaming import (
    _extract_raw_interrupt as _extract_raw_interrupt,
)
from agent.v2.streaming import (
    _sse as _sse,
)
from agent.v2.streaming import (
    _stream_graph as _stream_graph,
)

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
    resp = await _start_sse_response(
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
    resp.headers["Deprecation"] = "true"
    resp.headers["Link"] = '</api/v1/chat/runs>; rel="successor-version"'
    return resp


@router.post("/v2/chat/approval")
async def v2_chat_approval(body: ApprovalResumeRequest, request: Request) -> StreamingResponse:
    caller = _authenticate(request, body.conversation_id)
    runtime = get_runtime(request)
    resume_cmd: Command[Any] = Command(
        resume={"decision": body.decision, "feedback": body.feedback or ""}
    )
    resp = await _start_sse_response(
        request,
        runtime,
        caller,
        resume_cmd,
        kind="approval",
        message_preview=f"decision={body.decision}",
        hitl_decision=body.decision,
    )
    resp.headers["Deprecation"] = "true"
    resp.headers["Link"] = '</api/v1/chat/runs>; rel="successor-version"'
    return resp


@router.post("/internal/v1/rag/events")
async def v2_rag_webhook(request: Request) -> dict[str, object]:
    raw_body = await request.body()
    signature = request.headers.get("X-Internal-Signature") or ""
    timestamp = request.headers.get("X-Internal-Timestamp") or ""
    if not verify_signature(raw_body, signature, timestamp_header=timestamp):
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
