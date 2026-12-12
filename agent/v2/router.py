"""Clean FastAPI SSE routes for Saudade Agent v2 (`/v2/chat/*` & `/internal/v1/rag/events`)."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from collections.abc import AsyncIterator, Callable
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import StreamingResponse
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.checkpoint.memory import MemorySaver
from langgraph.types import Command, StreamMode
from pydantic import BaseModel, Field

from agent.api.authentication import verify_assertion_claims
from agent.v2.client import BlogV1Client
from agent.v2.extensions.registry import ExtensionRegistry
from agent.v2.graph import build_graph
from agent.v2.persistence import default_semantic_search
from agent.v2.prompt import format_user_turn
from agent.v2.rag_sync import RagWebhookEvent, handle_rag_event, verify_signature
from agent.v2.state import CallerIdentity
from agent.v2.tools import tools_for_role
from agent.v2.trace import TurnTrace, record_v2_trace, write_trace_sync
from config.settings import settings
from models.session import session_scope

logger = logging.getLogger(__name__)

router = APIRouter(tags=["v2"])


class ChatStreamRequest(BaseModel):
    conversation_id: int = Field(..., gt=0)
    message: str = Field(..., min_length=1, max_length=16000)
    page_context: dict[str, Any] | None = None
    images: list[str] | None = None


class ApprovalResumeRequest(BaseModel):
    conversation_id: int = Field(..., gt=0)
    decision: Literal["approve", "reject"]
    feedback: str | None = Field(default=None, max_length=2000)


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
    ) -> None:
        self._model_factory = model_factory
        self.checkpointer: BaseCheckpointSaver[Any] = checkpointer or MemorySaver()
        self.client = client or BlogV1Client()
        self.extensions = extensions or ExtensionRegistry([])
        self.semantic_search = (
            semantic_search if semantic_search is not None else default_semantic_search
        )

    def get_model(self) -> BaseChatModel:
        if self._model_factory is not None:
            return self._model_factory()
        from models.llm import get_llm

        return get_llm()


_DEFAULT_RUNTIME = V2Runtime()


def get_runtime(request: Request) -> V2Runtime:
    rt = getattr(request.app.state, "v2_runtime", None)
    return rt if isinstance(rt, V2Runtime) else _DEFAULT_RUNTIME


def _authenticate(request: Request, conversation_id: int) -> CallerIdentity:
    token = (request.headers.get("X-Agent-Assertion") or "").strip()
    claims = verify_assertion_claims(token) if token else None
    if not claims:
        raise HTTPException(status_code=401, detail="缺少有效的服务间身份断言")
    return CallerIdentity.from_claims(
        uid=int(claims["uid"]),
        role=claims.get("role"),
        delegation_token=str(claims.get("delegation") or ""),
        conversation_id=conversation_id,
    )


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
    for action in node_update.get("client_actions", []):
        frames.append(_sse("client_action", action))
    return frames


def _sse_events_from_update(data: dict[str, Any]) -> tuple[list[str], bool]:
    """Translate a LangGraph `updates` chunk into SSE frames and an interrupted flag."""
    if "__interrupt__" in data:
        interrupts = data["__interrupt__"]
        proposal = interrupts[0].value if interrupts else {}
        frame = _sse("approval_request", proposal if isinstance(proposal, dict) else {})
        return [frame], True

    frames: list[str] = []
    agent_update = data.get("agent")
    if isinstance(agent_update, dict):
        for msg in agent_update.get("messages", []):
            for call in getattr(msg, "tool_calls", []) or []:
                frames.append(
                    _sse("tool_start", {"call_id": call.get("id"), "tool": call.get("name")})
                )

    for node_name in ("tools", "approval"):
        node_update = data.get(node_name)
        if isinstance(node_update, dict):
            frames.extend(_tool_update_frames(node_update))
    return frames, False


def _provider_session_key(caller: CallerIdentity) -> str:
    """Stable, opaque routing key partitioned by `(uid, role, conversation_id)`."""
    raw = f"saudade-v2:{caller.uid}:{caller.role.value}:{caller.conversation_id}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _build_turn_graph(runtime: V2Runtime, caller: CallerIdentity) -> Any:
    extra = runtime.extensions.tools_for(caller.role, runtime.client)
    tools = tools_for_role(
        caller.role,
        client=runtime.client,
        semantic_search=runtime.semantic_search,
        extra_tools=extra,
    )
    with session_scope(_provider_session_key(caller)):
        model = runtime.get_model()
    return build_graph(
        model=model,
        tools=tools,
        role=caller.role,
        checkpointer=runtime.checkpointer,
    )


async def _stream_graph(
    runtime: V2Runtime,
    caller: CallerIdentity,
    graph_input: Any,
    *,
    kind: str = "stream",
    message_preview: str = "",
    hitl_decision: str | None = None,
) -> AsyncIterator[str]:
    graph = _build_turn_graph(runtime, caller)
    config: RunnableConfig = {
        "configurable": {
            "thread_id": caller.thread_id,
            "delegation_token": caller.delegation_token,
            "uid": caller.uid,
            "role": caller.role.value,
        },
        "recursion_limit": 20,
    }

    trace = TurnTrace(
        thread_id=caller.thread_id,
        uid=caller.uid,
        role=caller.role.value,
        conversation_id=caller.conversation_id,
        kind=kind,
        message_preview=message_preview,
        model=settings.active_llm_model,
        hitl_decision=hitl_decision,
    )
    reply_chunks: list[str] = []
    interrupted = False
    cancelled = False

    stream_modes: list[StreamMode] = ["messages", "updates"]
    try:
        yield _sse("accepted", {"thread_id": caller.thread_id})
        async for item in graph.astream(
            graph_input,
            config=config,
            stream_mode=stream_modes,
        ):
            if not isinstance(item, tuple) or len(item) != 2:
                continue
            mode, data = item
            if mode == "messages" and isinstance(data, tuple) and len(data) == 2:
                chunk, metadata = data
                if (
                    isinstance(chunk, AIMessage)
                    and isinstance(metadata, dict)
                    and metadata.get("langgraph_node") == "agent"
                    and isinstance(chunk.content, str)
                    and chunk.content
                ):
                    reply_chunks.append(chunk.content)
                    trace.mark_token(chunk.content)
                    yield _sse("token", {"text": chunk.content})
            elif mode == "updates" and isinstance(data, dict):
                trace.record_update(data)
                frames, did_interrupt = _sse_events_from_update(data)
                interrupted = interrupted or did_interrupt
                for frame in frames:
                    yield frame
    except (asyncio.CancelledError, GeneratorExit):
        cancelled = True
        trace.status = "cancelled"
        raise
    except Exception as exc:
        trace.status = "error"
        trace.error = f"{type(exc).__name__}: {exc}"[:300]
        logger.exception("[v2.stream] execution failed for thread=%s", caller.thread_id)
        err_payload = {"code": type(exc).__name__, "message": "处理请求时发生异常，请稍后重试。"}
        yield _sse("error", err_payload)
        return
    finally:
        if cancelled:
            write_trace_sync(trace.to_record())
        else:
            await record_v2_trace(trace)

    if not interrupted:
        yield _sse("done", {"reply": "".join(reply_chunks)})


@router.post("/v2/chat/stream")
async def v2_chat_stream(body: ChatStreamRequest, request: Request) -> StreamingResponse:
    caller = _authenticate(request, body.conversation_id)
    runtime = get_runtime(request)
    user_text = format_user_turn(body.message, caller, page_context=body.page_context)
    return StreamingResponse(
        _stream_graph(
            runtime,
            caller,
            {"messages": [HumanMessage(content=user_text)]},
            kind="stream",
            message_preview=body.message,
        ),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.post("/v2/chat/approval")
async def v2_chat_approval(body: ApprovalResumeRequest, request: Request) -> StreamingResponse:
    caller = _authenticate(request, body.conversation_id)
    runtime = get_runtime(request)
    resume_cmd: Command[Any] = Command(
        resume={"decision": body.decision, "feedback": body.feedback or ""}
    )
    return StreamingResponse(
        _stream_graph(
            runtime,
            caller,
            resume_cmd,
            kind="approval",
            message_preview=f"decision={body.decision}",
            hitl_decision=body.decision,
        ),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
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
