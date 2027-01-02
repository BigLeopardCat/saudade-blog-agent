"""Fault-injection tests for transient LLM fallback middleware and provider config."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import httpx
import openai
import pytest
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.memory import MemorySaver
from langgraph.errors import GraphInterrupt

from agent.v2.fallback import (
    FallbackStats,
    ResilientModelFallbackMiddleware,
    _strip_provider_specific_settings,
    is_fallback_eligible_error,
)
from agent.v2.graph import build_graph
from agent.v2.state import CallerIdentity, Role, RunContext
from config.settings import Settings


class _FailingChatModel(GenericFakeChatModel):
    """Test double that always raises a preconfigured exception."""

    exc_factory: Any = None
    calls: int = 0

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: Any = None,
        **kwargs: Any,
    ) -> ChatResult:
        self.calls += 1
        raise self.exc_factory()

    async def _agenerate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: Any = None,
        **kwargs: Any,
    ) -> ChatResult:
        self.calls += 1
        raise self.exc_factory()

    def bind_tools(self, tools: Sequence[Any], **kwargs: Any) -> Any:
        return self


class _StaticReplyModel(GenericFakeChatModel):
    reply_text: str = "fallback ok"
    calls: int = 0

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: Any = None,
        **kwargs: Any,
    ) -> ChatResult:
        self.calls += 1
        return ChatResult(generations=[ChatGeneration(message=AIMessage(content=self.reply_text))])

    async def _agenerate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: Any = None,
        **kwargs: Any,
    ) -> ChatResult:
        self.calls += 1
        return ChatResult(generations=[ChatGeneration(message=AIMessage(content=self.reply_text))])

    def bind_tools(self, tools: Sequence[Any], **kwargs: Any) -> Any:
        return self


def _http_status_error(status: int) -> openai.APIStatusError:
    req = httpx.Request("POST", "https://api.example.test/v1/chat/completions")
    resp = httpx.Response(status, request=req)
    return openai.APIStatusError(f"HTTP {status}", response=resp, body={"error": "simulated"})


def test_transient_error_classification_matrix() -> None:
    req = httpx.Request("POST", "https://api.example.test/v1/chat/completions")
    # Eligible transient failures
    assert is_fallback_eligible_error(httpx.ReadTimeout("timeout", request=req))
    assert is_fallback_eligible_error(openai.APITimeoutError(request=req))
    assert is_fallback_eligible_error(openai.APIConnectionError(request=req))
    assert is_fallback_eligible_error(_http_status_error(402))
    assert is_fallback_eligible_error(_http_status_error(429))
    assert is_fallback_eligible_error(_http_status_error(500))
    assert is_fallback_eligible_error(_http_status_error(502))
    assert is_fallback_eligible_error(_http_status_error(503))
    assert is_fallback_eligible_error(_http_status_error(504))
    # Non-eligible client / control-flow errors
    assert not is_fallback_eligible_error(_http_status_error(400))
    assert not is_fallback_eligible_error(_http_status_error(401))
    assert not is_fallback_eligible_error(_http_status_error(403))
    assert not is_fallback_eligible_error(_http_status_error(422))
    assert not is_fallback_eligible_error(ValueError("bad prompt"))
    assert not is_fallback_eligible_error(GraphInterrupt(()))


@pytest.mark.anyio
async def test_graph_fails_over_on_transient_503_and_records_stats() -> None:
    primary = _FailingChatModel(
        messages=iter([]),
        exc_factory=lambda: _http_status_error(503),
    )
    backup = _StaticReplyModel(messages=iter([]), reply_text="已由备用模型无缝接管回复")
    stats = FallbackStats()

    graph = build_graph(
        model=primary,
        fallback_models=(backup,),
        fallback_stats=stats,
        tools=[],
        role=Role.VISITOR,
        checkpointer=MemorySaver(),
        enable_summarization=False,
    )
    caller = CallerIdentity(uid=0, role=Role.VISITOR, conversation_id=9001)
    cfg: RunnableConfig = {"configurable": {"thread_id": caller.thread_id}}
    result = await graph.ainvoke(
        {"messages": [HumanMessage(content="你好")]},
        config=cfg,
        context=RunContext.from_caller(caller),
    )

    assert primary.calls == 1
    assert backup.calls == 1
    assert result["messages"][-1].content == "已由备用模型无缝接管回复"
    snap = stats.snapshot()
    assert snap["triggered"] == 1
    assert snap["succeeded"] == 1
    assert snap["failed"] == 0
    assert "503" in snap["last_reason"]


@pytest.mark.anyio
async def test_graph_does_not_fail_over_on_non_retryable_400() -> None:
    primary = _FailingChatModel(
        messages=iter([]),
        exc_factory=lambda: _http_status_error(400),
    )
    backup = _StaticReplyModel(messages=iter([]), reply_text="should not run")
    stats = FallbackStats()

    graph = build_graph(
        model=primary,
        fallback_models=(backup,),
        fallback_stats=stats,
        tools=[],
        role=Role.VISITOR,
        checkpointer=MemorySaver(),
        enable_summarization=False,
    )
    caller = CallerIdentity(uid=0, role=Role.VISITOR, conversation_id=9002)
    cfg: RunnableConfig = {"configurable": {"thread_id": caller.thread_id}}

    with pytest.raises(openai.APIStatusError):
        await graph.ainvoke(
            {"messages": [HumanMessage(content="触发 400")]},
            config=cfg,
            context=RunContext.from_caller(caller),
        )

    assert primary.calls == 1
    assert backup.calls == 0
    assert stats.snapshot()["triggered"] == 0


@pytest.mark.anyio
async def test_graph_records_failure_when_all_fallbacks_exhausted() -> None:
    primary = _FailingChatModel(
        messages=iter([]),
        exc_factory=lambda: _http_status_error(429),
    )
    backup = _FailingChatModel(
        messages=iter([]),
        exc_factory=lambda: _http_status_error(502),
    )
    stats = FallbackStats()

    graph = build_graph(
        model=primary,
        fallback_models=(backup,),
        fallback_stats=stats,
        tools=[],
        role=Role.VISITOR,
        checkpointer=MemorySaver(),
        enable_summarization=False,
    )
    caller = CallerIdentity(uid=0, role=Role.VISITOR, conversation_id=9003)
    cfg: RunnableConfig = {"configurable": {"thread_id": caller.thread_id}}

    with pytest.raises(openai.APIStatusError):
        await graph.ainvoke(
            {"messages": [HumanMessage(content="主备都挂了")]},
            config=cfg,
            context=RunContext.from_caller(caller),
        )

    assert primary.calls == 1
    assert backup.calls == 1
    snap = stats.snapshot()
    assert snap["triggered"] == 1
    assert snap["succeeded"] == 0
    assert snap["failed"] == 1


def test_settings_fallback_resolution() -> None:
    s_off = Settings(llm_provider="qwen", qwen_api_key="sk-primary")
    assert not s_off.fallback_llm_configured

    s_same = Settings(
        llm_provider="qwen",
        qwen_api_key="sk-primary",
        llm_fallback_provider="qwen",
        llm_fallback_model="qwen3.6-flash",
    )
    assert not s_same.fallback_llm_configured

    s_on = Settings(
        llm_provider="opencode",
        opencode_api_key="sk-primary",
        llm_fallback_provider="deepseek",
        deepseek_api_key="sk-backup",
    )
    assert s_on.fallback_llm_configured
    prov, model, base, key = s_on.resolve_provider_config(
        s_on.llm_fallback_provider,
        model=s_on.llm_fallback_model,
        base_url=s_on.llm_fallback_base_url,
        api_key=s_on.llm_fallback_api_key,
    )
    assert prov == "deepseek"
    assert model == "deepseek-v4-flash"
    assert base == "https://api.deepseek.com"
    assert key == "sk-backup"


def test_sync_fallback_chain_and_setting_sanitization() -> None:
    primary = _FailingChatModel(
        messages=iter([]),
        exc_factory=lambda: _http_status_error(503),
    )
    backup1 = _FailingChatModel(
        messages=iter([]),
        exc_factory=lambda: _http_status_error(429),
    )
    backup2 = _StaticReplyModel(messages=iter([]), reply_text="backup-2 ok")
    stats = FallbackStats()
    mw = ResilientModelFallbackMiddleware((backup1, backup2), stats=stats)

    class _FakeReq:
        def __init__(self, model: Any, model_settings: dict[str, Any]) -> None:
            self.model = model
            self.model_settings = model_settings

        def override(self, **kwargs: Any) -> _FakeReq:
            return _FakeReq(
                kwargs.get("model", self.model),
                kwargs.get("model_settings", self.model_settings),
            )

    req: Any = _FakeReq(
        primary,
        {"temperature": 0.5, "extra_body": {"thinking": True}, "prompt_cache_key": "k1"},
    )
    sanitized = _strip_provider_specific_settings(req)
    assert sanitized.model_settings == {"temperature": 0.5}

    def _handler(r: Any) -> Any:
        return r.model.invoke([HumanMessage(content="ping")])

    res = mw.wrap_model_call(req, _handler)
    assert isinstance(res, AIMessage)
    assert res.content == "backup-2 ok"
    assert primary.calls == 1
    assert backup1.calls == 1
    assert backup2.calls == 1
    assert stats.snapshot()["succeeded"] == 1


@pytest.mark.anyio
async def test_fallback_stops_immediately_when_backup_raises_400() -> None:
    primary = _FailingChatModel(
        messages=iter([]),
        exc_factory=lambda: _http_status_error(503),
    )
    backup1 = _FailingChatModel(
        messages=iter([]),
        exc_factory=lambda: _http_status_error(400),
    )
    backup2 = _StaticReplyModel(messages=iter([]), reply_text="should not be reached")
    stats = FallbackStats()

    graph = build_graph(
        model=primary,
        fallback_models=(backup1, backup2),
        fallback_stats=stats,
        tools=[],
        role=Role.VISITOR,
        checkpointer=MemorySaver(),
        enable_summarization=False,
    )
    caller = CallerIdentity(uid=0, role=Role.VISITOR, conversation_id=9004)
    cfg: RunnableConfig = {"configurable": {"thread_id": caller.thread_id}}
    with pytest.raises(openai.APIStatusError):
        await graph.ainvoke(
            {"messages": [HumanMessage(content="bad request on backup")]},
            config=cfg,
            context=RunContext.from_caller(caller),
        )
    assert backup1.calls == 1
    assert backup2.calls == 0
    assert stats.snapshot()["failed"] == 1


def test_billing_403_and_circuit_breaker_short_circuit_and_recovery() -> None:
    req_http = httpx.Request("POST", "https://opencode.ai/zen/go/v1/chat/completions")
    billing_resp = httpx.Response(403, request=req_http)
    billing_403 = openai.PermissionDeniedError(
        "The OpenCode Go subscription ended because its payment method needs authorization",
        response=billing_resp,
        body={"error": {"type": "permission_error", "message": "subscription ended"}},
    )
    assert is_fallback_eligible_error(billing_403)
    assert not is_fallback_eligible_error(_http_status_error(403))

    now = [100.0]
    primary_should_fail = [True]

    class _TogglePrimary(GenericFakeChatModel):
        calls: int = 0

        def _generate(
            self,
            messages: list[BaseMessage],
            stop: list[str] | None = None,
            run_manager: Any = None,
            **kwargs: Any,
        ) -> ChatResult:
            self.calls += 1
            if primary_should_fail[0]:
                raise billing_403
            return ChatResult(generations=[ChatGeneration(message=AIMessage(content="primary ok"))])

    primary = _TogglePrimary(messages=iter([]))
    backup = _StaticReplyModel(messages=iter([]), reply_text="backup ok")
    stats = FallbackStats()
    mw = ResilientModelFallbackMiddleware(
        (backup,),
        stats=stats,
        circuit_failure_threshold=2,
        circuit_cooldown_s=30.0,
        clock=lambda: now[0],
    )

    class _Req:
        def __init__(self, model: Any) -> None:
            self.model = model
            self.model_settings: dict[str, Any] = {}

        def override(self, **kwargs: Any) -> _Req:
            return _Req(kwargs.get("model", self.model))

    def _run(r: Any) -> Any:
        return r.model.invoke([HumanMessage(content="hi")])

    # First 2 failures open the circuit.
    assert mw.wrap_model_call(_Req(primary), _run).content == "backup ok"  # type: ignore[union-attr]
    assert mw.wrap_model_call(_Req(primary), _run).content == "backup ok"  # type: ignore[union-attr]
    assert primary.calls == 2
    assert stats.is_circuit_open(now=now[0])

    # During cooldown, primary is skipped completely (zero wasted latency).
    now[0] = 110.0
    assert mw.wrap_model_call(_Req(primary), _run).content == "backup ok"  # type: ignore[union-attr]
    assert primary.calls == 2
    assert stats.snapshot()["circuit_short_circuits"] == 1

    # After cooldown expires, half-open probe restores primary on success.
    now[0] = 135.0
    primary_should_fail[0] = False
    assert mw.wrap_model_call(_Req(primary), _run).content == "primary ok"  # type: ignore[union-attr]
    assert primary.calls == 3
    assert not stats.is_circuit_open(now=now[0])
    assert stats.snapshot()["consecutive_primary_failures"] == 0


@pytest.mark.anyio
async def test_catalog_report_and_soft_tool_budget_hint() -> None:
    from langchain_core.messages import ToolMessage

    from agent.v2.client import BlogV1Client
    from agent.v2.middleware import ToolCallIdMiddleware, turn_tool_dedup_scope
    from agent.v2.tools.admin_reports import _fetch_article_catalog

    def _handler(req: httpx.Request) -> httpx.Response:
        assert req.url.path == "/api/v1/admin/articles"
        return httpx.Response(
            200,
            json={
                "ok": True,
                "data": [
                    {
                        "id": 10,
                        "title": "Rust 并发实战",
                        "category": {"id": 1, "name": "后端"},
                        "tags": ["Rust", "Tokio"],
                        "is_public": True,
                        "has_cover": True,
                        "stats": {"views": 120},
                    },
                    {
                        "id": 11,
                        "title": "草稿文章",
                        "category": {"id": 2, "name": "AI"},
                        "tags": ["LangGraph"],
                        "is_public": False,
                        "has_cover": False,
                        "stats": {"views": 0},
                    },
                ],
            },
        )

    client = BlogV1Client(
        base_url="http://mock.local", transport=httpx.MockTransport(_handler)
    )
    try:
        report = await _fetch_article_catalog(client)
        assert "全站文章技术覆盖盘点" in report
        assert "共 2 篇：公开 1 / 非公开 1" in report
        assert "后端(1)" in report and "Rust(1)" in report
        assert "#10 《Rust 并发实战》" in report
    finally:
        await client.aclose()

    mw = ToolCallIdMiddleware(tool_budget=3)

    class _FakeToolReq:
        def __init__(self, cid: str, idx: int) -> None:
            self.tool_call = {"id": cid, "name": "admin_list", "args": {"page": idx}}

    with turn_tool_dedup_scope():
        r1 = mw.wrap_tool_call(
            _FakeToolReq("c1", 1),  # type: ignore[arg-type]
            lambda r: ToolMessage(content="p1", name="admin_list", tool_call_id="c1"),
        )
        r2 = mw.wrap_tool_call(
            _FakeToolReq("c2", 2),  # type: ignore[arg-type]
            lambda r: ToolMessage(content="p2", name="admin_list", tool_call_id="c2"),
        )
    assert isinstance(r1, ToolMessage) and "即将达到上限" not in str(r1.content)
    assert isinstance(r2, ToolMessage) and "即将达到上限（剩余 1 次）" in str(r2.content)

