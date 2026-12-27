"""Tests for ADR-0041 S2 foundations: EphemeralContextMiddleware and ToolRegistry."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import httpx
import jwt
import pytest
from langchain_core.messages import AIMessage, HumanMessage
from langchain_core.tools import StructuredTool
from langgraph.checkpoint.memory import MemorySaver

from agent.main import create_app
from agent.v2.client import BlogV1Client
from agent.v2.middleware import inject_ephemeral_context
from agent.v2.registry import (
    ADMIN_ROLES,
    ALL_TOOL_ROLES,
    AutonomyLevel,
    CardPresentation,
    ToolRegistry,
    ToolSpec,
)
from agent.v2.router import ChatSlotPool, V2Runtime
from agent.v2.runs.store import InMemoryRunStore
from agent.v2.state import RiskTier, Role, RunContext
from config.settings import settings
from tests.v2.test_run_model_and_security import _RecordingModel, _wait_terminal

_SECRET = "s2-ephemeral-test-secret-0123456789abcdef"


def _sign(uid: int, role: str = "user") -> str:
    now = datetime.now(UTC)
    return jwt.encode(
        {
            "sub": uid,
            "aud": "agent",
            "role": role,
            "delegation": "TOK",
            "iat": int(now.timestamp()),
            "exp": int(now.timestamp()) + 300,
        },
        _SECRET,
        algorithm="HS256",
    )


def test_inject_ephemeral_context_only_decorates_latest_human_message() -> None:
    m1 = HumanMessage(id="m1", content="第一轮消息")
    a1 = AIMessage(id="a1", content="第一轮回复")
    m2 = HumanMessage(id="m2", content="总结一下当前页面")
    ctx = RunContext(
        uid=7,
        role=Role.USER,
        page_context={"url": "/article/42", "title": "Rust 异步", "page_excerpt": "核心正文片段"},
        now=datetime(2026, 12, 19, 17, 30, tzinfo=UTC),
    )

    out = inject_ephemeral_context([m1, a1, m2], ctx)

    assert out[0].content == "第一轮消息"
    assert out[1].content == "第一轮回复"
    assert "[上下文:" in str(out[2].content)
    assert "当前页面: /article/42" in str(out[2].content)
    assert "核心正文片段" in str(out[2].content)
    assert "总结一下当前页面" in str(out[2].content)
    # Original HumanMessage must never be mutated in place.
    assert m2.content == "总结一下当前页面"


@pytest.mark.anyio
async def test_ephemeral_page_excerpt_never_persisted_across_turns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "agent_assertion_secret", _SECRET)
    model = _RecordingModel(
        responses=[
            AIMessage(content="这是关于页面 A 的解答"),
            AIMessage(content="现在你在页面 B"),
        ]
    )
    saver = MemorySaver()
    store = InMemoryRunStore()
    slots = ChatSlotPool(4)
    client = BlogV1Client(
        base_url="http://mock.local",
        transport=httpx.MockTransport(
            lambda _r: httpx.Response(200, json={"ok": True, "data": []})
        ),
    )
    runtime = V2Runtime(
        model_factory=lambda: model,
        checkpointer=saver,
        client=client,
        semantic_search=lambda _q, _lim: [],
        run_store=store,
        slot_pool=slots,
    )
    app = create_app()
    app.state.chat_slots = slots
    app.state.v2_runtime = runtime
    app.state.runtime = runtime
    app.state.run_manager = runtime.run_manager
    headers = {"X-Agent-Assertion": _sign(uid=15, role="user")}

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
        r1 = await http.post(
            "/v1/threads/u15:c1/runs",
            json={
                "message": "这页写了什么",
                "page_context": {"url": "/article/1", "page_excerpt": "PAGE_A_SECRET_EXCERPT"},
            },
            headers=headers,
        )
        await _wait_terminal(http, r1.json()["run"]["run_id"], headers)

        r2 = await http.post(
            "/v1/threads/u15:c1/runs",
            json={
                "message": "现在这页呢",
                "page_context": {"url": "/article/2", "page_excerpt": "PAGE_B_CURRENT_EXCERPT"},
            },
            headers=headers,
        )
        await _wait_terminal(http, r2.json()["run"]["run_id"], headers)

    await runtime.aclose()

    # Turn 1 saw PAGE_A_SECRET_EXCERPT; Turn 2 sees ONLY PAGE_B_CURRENT_EXCERPT, never stale A!
    turn1_text = "\n".join(model.seen_prompts[0])
    turn2_text = "\n".join(model.seen_prompts[1])
    assert "PAGE_A_SECRET_EXCERPT" in turn1_text
    assert "PAGE_B_CURRENT_EXCERPT" in turn2_text
    assert "PAGE_A_SECRET_EXCERPT" not in turn2_text


def test_tool_registry_drives_roles_hitl_steward_and_cards() -> None:
    async def _noop(x: str = "") -> str:
        return x

    read_tool = StructuredTool.from_function(coroutine=_noop, name="search_demo", description="r")
    write_tool = StructuredTool.from_function(coroutine=_noop, name="tag_demo", description="w")
    del_tool = StructuredTool.from_function(coroutine=_noop, name="delete_demo", description="d")

    def _del_card(args: Any) -> CardPresentation:
        return CardPresentation(
            title="请确认：永久删除",
            summary=f"删除 {args.get('x')}",
            fields=({"label": "目标", "value": str(args.get("x"))},),
        )

    reg = ToolRegistry(
        [
            ToolSpec(
                tool=read_tool,
                roles=ALL_TOOL_ROLES,
                risk=RiskTier.TIER_0_READ,
                autonomy=AutonomyLevel.OBSERVE,
            ),
            ToolSpec(
                tool=write_tool,
                roles=ADMIN_ROLES,
                risk=RiskTier.TIER_1_LOW_WRITE,
                autonomy=AutonomyLevel.NOTIFY,
            ),
            ToolSpec(
                tool=del_tool,
                roles=ADMIN_ROLES,
                risk=RiskTier.TIER_2_HIGH_WRITE,
                autonomy=AutonomyLevel.NEVER,
                card_renderer=_del_card,
            ),
        ]
    )

    assert [t.name for t in reg.tools_for_role(Role.ZAKO)] == []
    assert [t.name for t in reg.tools_for_role(Role.VISITOR)] == ["search_demo"]
    assert [t.name for t in reg.tools_for_role(Role.ADMIN)] == [
        "search_demo",
        "tag_demo",
        "delete_demo",
    ]
    assert reg.interrupt_map(Role.ADMIN) == {"delete_demo": True}
    assert reg.interrupt_map(Role.ADMIN, strict_mode=True) == {
        "tag_demo": True,
        "delete_demo": True,
    }
    assert reg.risk_for("unknown_mcp_tool") is RiskTier.TIER_2_HIGH_WRITE
    assert [t.name for t in reg.steward_tools(max_autonomy=AutonomyLevel.NOTIFY)] == [
        "search_demo",
        "tag_demo",
    ]
    proposal = reg.build_proposal([{"id": "c1", "name": "delete_demo", "args": {"x": "#42"}}])
    assert proposal.proposal_id.startswith("prop_")
    assert proposal.title == "请确认：永久删除"
    assert proposal.items[0].fields == ({"label": "目标", "value": "#42"},)
    assert reg.estimate_schema_tokens(Role.ADMIN) > 0


def test_builtin_schema_token_budget_and_static_risk_separation() -> None:
    from agent.v2.prompt import build_system_prompt
    from agent.v2.tools import build_tool_registry

    visitor_reg = build_tool_registry(role=Role.VISITOR)
    visitor_tokens = (
        visitor_reg.estimate_schema_tokens(Role.VISITOR)
        + (len(build_system_prompt(Role.VISITOR)) + 2) // 3
    )
    assert visitor_tokens <= 2_500

    admin_reg = build_tool_registry(role=Role.ADMIN)
    admin_tokens = (
        admin_reg.estimate_schema_tokens(Role.ADMIN)
        + (len(build_system_prompt(Role.ADMIN)) + 2) // 3
    )
    assert admin_tokens <= 7_000
    hitl = admin_reg.interrupt_map(Role.ADMIN)
    assert set(hitl) == {
        "my_delete_notifications",
        "my_delete_messages",
        "admin_delete_records",
        "admin_sanction_account",
        "admin_publish_announcement",
        "admin_reply_comment",
        "generate_image",
    }
    # Every Tier 2 built-in tool must be hard-blocked for autonomous Steward execution.
    for tool_name in hitl:
        spec = admin_reg.spec_for(tool_name)
        assert spec is not None and spec.autonomy is AutonomyLevel.NEVER


@pytest.mark.anyio
async def test_tool_call_id_idempotency_and_hitl_edit_decision(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "agent_assertion_secret", _SECRET)
    seen_writes: list[tuple[str, str | None, bytes]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        seen_writes.append(
            (request.url.path, request.headers.get("Idempotency-Key"), request.content)
        )
        return httpx.Response(200, json={"ok": True, "data": {"affected": 1}})

    model = _RecordingModel(
        responses=[
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "id": "call_ann_edit_1",
                        "name": "admin_publish_announcement",
                        "args": {"title": "原草稿标题", "content": "原正文"},
                    }
                ],
            ),
            AIMessage(content="已按修改后的标题发布公告。"),
        ]
    )
    saver = MemorySaver()
    store = InMemoryRunStore()
    slots = ChatSlotPool(4)
    client = BlogV1Client(base_url="http://mock.local", transport=httpx.MockTransport(_handler))
    runtime = V2Runtime(
        model_factory=lambda: model,
        checkpointer=saver,
        client=client,
        semantic_search=lambda _q, _lim: [],
        run_store=store,
        slot_pool=slots,
    )
    app = create_app()
    app.state.chat_slots = slots
    app.state.v2_runtime = runtime
    app.state.runtime = runtime
    app.state.run_manager = runtime.run_manager
    headers = {"X-Agent-Assertion": _sign(uid=1, role="admin")}

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
        r1 = await http.post(
            "/v1/threads/u1:c88/runs",
            json={"message": "发一条公告"},
            headers=headers,
        )
        run1_id = r1.json()["run"]["run_id"]
        interrupted = await _wait_terminal(http, run1_id, headers)
        assert interrupted["status"] == "interrupted"
        proposal_id = interrupted["proposal_id"]

        r2 = await http.post(
            f"/v1/runs/{run1_id}/resume",
            json={
                "proposal_id": proposal_id,
                "decision": "edit",
                "edited_action": {
                    "name": "admin_publish_announcement",
                    "args": {"title": "修正后的正式标题", "content": "修正正文"},
                },
            },
            headers=headers,
        )
        assert r2.status_code == 202
        done = await _wait_terminal(http, r2.json()["run"]["run_id"], headers)
        assert done["status"] == "succeeded"

    await runtime.aclose()
    assert len(seen_writes) == 1
    path, idem_key, body = seen_writes[0]
    assert path == "/api/v1/admin/announcements"
    assert idem_key is not None and "call_ann_edit_1" in idem_key
    assert "修正后的正式标题".encode() in body


@pytest.mark.anyio
async def test_domain_event_client_polls_and_advances_cursor_monotonically() -> None:
    from agent.v2.events import DomainEventClient, InMemoryCursorStore

    seen_queries: list[dict[str, str]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        assert request.headers.get("Authorization") == "Bearer test-internal-secret"
        params = dict(request.url.params)
        seen_queries.append(params)
        after = int(params.get("after_seq", "0"))
        if after == 0:
            return httpx.Response(
                200,
                json={
                    "data": {
                        "items": [
                            {
                                "seq": 10,
                                "event_type": "article.upserted",
                                "entity_type": "article",
                                "entity_id": 42,
                                "version": 1001,
                                "payload": {"updated_at": "2026-12-19T17:00:00+08:00"},
                            }
                        ],
                        "next_after_seq": 10,
                        "has_more": False,
                    }
                },
            )
        return httpx.Response(
            200,
            json={"data": {"items": [], "next_after_seq": after, "has_more": False}},
        )

    store = InMemoryCursorStore()
    client = DomainEventClient(
        consumer_name="rag",
        cursor_store=store,
        base_url="http://mock-rust.local",
        token="test-internal-secret",
        transport=httpx.MockTransport(_handler),
    )

    events, next_seq, has_more = await client.fetch_batch(prefix="article.")
    assert len(events) == 1
    assert events[0].entity_id == 42 and next_seq == 10 and has_more is False
    # Cursor has not advanced until explicitly acknowledged.
    assert await store.get_cursor("rag") == 0

    await client.acknowledge(next_seq)
    assert await store.get_cursor("rag") == 10
    # Monotonic guard: older seq cannot regress cursor.
    await client.acknowledge(3)
    assert await store.get_cursor("rag") == 10

    events2, next_seq2, _ = await client.fetch_batch(prefix="article.")
    assert events2 == [] and next_seq2 == 10
    assert seen_queries[1]["after_seq"] == "10"
