"""Tests for ADR-0041 S0 (credential isolation, thread guard) and S1 (Agent-side Run model)."""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

import httpx
import jwt
import pytest
from langchain_core.callbacks import AsyncCallbackManagerForLLMRun, CallbackManagerForLLMRun
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langgraph.checkpoint.memory import MemorySaver

from agent.main import create_app
from agent.v2.client import BlogV1Client
from agent.v2.router import ChatSlotPool, V2Runtime
from agent.v2.runs.models import RunRecord, RunStatus
from agent.v2.runs.settler import HttpRunSettler, sign_internal_body
from agent.v2.runs.store import InMemoryRunStore
from config.settings import settings

_TEST_SECRET = "s0-s1-test-assertion-secret-0123456789abcdef"


def _make_assertion(
    uid: int,
    role: str = "admin",
    *,
    delegation: str = "SECRET_DELEGATION_JWT_XYZ",
) -> str:
    now = datetime.now(UTC)
    payload = {
        "sub": uid,
        "aud": "agent",
        "role": role,
        "delegation": delegation,
        "iat": int(now.timestamp()),
        "exp": int((now + timedelta(minutes=5)).timestamp()),
    }
    return jwt.encode(payload, _TEST_SECRET, algorithm="HS256")


class _RecordingModel(BaseChatModel):
    """Scripted async chat model that records inputs and optionally delays or fails."""

    responses: list[AIMessage]
    delay_s: float = 0.0
    fail_on_call: int | None = None
    cursor: int = 0
    seen_prompts: list[list[str]] = []

    @property
    def _llm_type(self) -> str:
        return "recording-test-model"

    def bind_tools(self, tools: Sequence[Any], **kwargs: Any) -> _RecordingModel:
        return self

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: CallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> ChatResult:
        self.seen_prompts.append([str(getattr(m, "content", "")) for m in messages])
        call_idx = self.cursor
        self.cursor += 1
        if self.fail_on_call is not None and call_idx == self.fail_on_call:
            raise RuntimeError("upstream boom")
        idx = min(call_idx, len(self.responses) - 1)
        return ChatResult(generations=[ChatGeneration(message=self.responses[idx])])

    async def _agenerate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: AsyncCallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> ChatResult:
        if self.delay_s > 0:
            await asyncio.sleep(self.delay_s)
        return self._generate(messages, stop=stop)


class _RecordingSettler:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, str]] = []

    async def settle(
        self,
        run: RunRecord,
        *,
        outcome: Literal["commit", "refund"],
        preview: str = "",
    ) -> None:
        self.calls.append((run.run_id, outcome, preview))


def _make_mock_blog_client(seen_auth: list[str]) -> BlogV1Client:
    def _handler(request: httpx.Request) -> httpx.Response:
        seen_auth.append(request.headers.get("Authorization", ""))
        if request.method == "DELETE":
            return httpx.Response(200, json={"ok": True, "data": {"deleted": [42]}})
        return httpx.Response(
            200,
            json={
                "ok": True,
                "data": [{"id": 1, "title": "Rust 异步实战", "views": 100}],
                "meta": {"total": 1},
            },
        )

    return BlogV1Client(
        base_url="http://mock-blog.local",
        transport=httpx.MockTransport(_handler),
    )


def _build_test_app(
    model: BaseChatModel,
    *,
    seen_auth: list[str] | None = None,
    settler: _RecordingSettler | None = None,
    slot_limit: int = 8,
) -> tuple[Any, MemorySaver, V2Runtime]:
    saver = MemorySaver()
    store = InMemoryRunStore()
    slots = ChatSlotPool(slot_limit)
    client = _make_mock_blog_client(seen_auth if seen_auth is not None else [])
    runtime = V2Runtime(
        model_factory=lambda: model,
        checkpointer=saver,
        client=client,
        semantic_search=lambda _q, _lim: [],
        run_store=store,
        slot_pool=slots,
        settler=settler,
    )
    app = create_app()
    app.state.chat_slots = slots
    app.state.v2_runtime = runtime
    app.state.runtime = runtime
    app.state.run_manager = runtime.run_manager
    return app, saver, runtime


def _assert_zero_secrets_in_checkpoints(saver: MemorySaver, secret_value: str) -> None:
    forbidden_keys = ("delegation_token", "token", "credential", "authorization")
    count = 0
    for ns_map in saver.storage.values():
        for ckpt_map in ns_map.values():
            for _cid, (_ckpt, metadata, _parent) in ckpt_map.items():
                count += 1
                meta_text = str(metadata)
                assert secret_value not in meta_text
                if isinstance(metadata, dict):
                    for key in metadata:
                        lowered = str(key).lower()
                        assert all(bad not in lowered for bad in forbidden_keys), (
                            f"Sensitive key leaked into checkpoint metadata: {key}"
                        )
    assert count > 0, "Expected at least one checkpoint to be inspected"


async def _wait_terminal(client: httpx.AsyncClient, run_id: str, headers: dict[str, str]) -> dict:
    for _ in range(100):
        resp = await client.get(f"/v1/runs/{run_id}", headers=headers)
        assert resp.status_code == 200
        body = resp.json()
        if body["status"] in {"succeeded", "interrupted", "failed", "cancelled"}:
            return body
        await asyncio.sleep(0.02)
    raise AssertionError(f"Run {run_id} did not reach terminal state in time")


@pytest.mark.anyio
async def test_s0_credentials_never_persisted_in_checkpoint_metadata(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "agent_assertion_secret", _TEST_SECRET)
    seen_auth: list[str] = []
    model = _RecordingModel(
        responses=[
            AIMessage(
                content="",
                tool_calls=[
                    {"id": "call_1", "name": "search_articles", "args": {"query": "Rust"}}
                ],
            ),
            AIMessage(content="找到《Rust 异步实战》啦！"),
        ]
    )
    app, saver, runtime = _build_test_app(model, seen_auth=seen_auth)
    token = _make_assertion(uid=1, role="admin", delegation="SECRET_JWT_NEVER_STORE")
    headers = {"X-Agent-Assertion": token}

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
        r = await http.post(
            "/v1/threads/u1:c101/runs",
            json={"message": "搜一下 Rust 文章"},
            headers=headers,
        )
        assert r.status_code == 202
        run_id = r.json()["run"]["run_id"]
        final = await _wait_terminal(http, run_id, headers)
        assert final["status"] == RunStatus.SUCCEEDED.value

    await runtime.aclose()
    assert seen_auth and seen_auth[0] == "Bearer SECRET_JWT_NEVER_STORE"
    _assert_zero_secrets_in_checkpoints(saver, "SECRET_JWT_NEVER_STORE")


@pytest.mark.anyio
async def test_s0_runs_api_rejects_concurrent_turn_on_same_thread(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "agent_assertion_secret", _TEST_SECRET)
    model = _RecordingModel(responses=[AIMessage(content="慢回复")], delay_s=0.25)
    app, _saver, runtime = _build_test_app(model)
    headers = {"X-Agent-Assertion": _make_assertion(uid=3, role="user")}

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
        first = await http.post(
            "/v1/threads/u3:c77/runs",
            json={"message": "第一句"},
            headers=headers,
        )
        await asyncio.sleep(0.03)
        second = await http.post(
            "/v1/threads/u3:c77/runs",
            json={"message": "并发第二句"},
            headers=headers,
        )
        run_id = first.json()["run"]["run_id"]
        ev = await http.get(f"/v1/runs/{run_id}/events", headers=headers)

    await runtime.aclose()
    assert first.status_code == 202
    assert second.status_code == 409
    assert "event: done" in ev.text


@pytest.mark.anyio
async def test_s1_decoupled_run_survives_disconnect_and_replays_after_seq(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "agent_assertion_secret", _TEST_SECRET)
    settler = _RecordingSettler()
    model = _RecordingModel(
        responses=[AIMessage(content="这是断线重连后依然完整保留的回复。")],
        delay_s=0.15,
    )
    app, _saver, runtime = _build_test_app(model, settler=settler)
    headers = {"X-Agent-Assertion": _make_assertion(uid=5, role="user")}

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
        created = await http.post(
            "/v1/threads/u5:c1/runs",
            json={"message": "你好", "client_turn_id": "turn-001"},
            headers=headers,
        )
        assert created.status_code == 202
        run_id = created.json()["run"]["run_id"]

        # Connect and immediately drop after reading the first SSE event (`accepted`, seq=1).
        async with http.stream("GET", f"/v1/runs/{run_id}/events", headers=headers) as resp:
            assert resp.status_code == 200
            first_lines: list[str] = []
            async for line in resp.aiter_lines():
                first_lines.append(line)
                if line == "":
                    break
        assert any("id: 1" in line for line in first_lines)

        # Run must continue in background and complete despite client disconnect.
        final = await _wait_terminal(http, run_id, headers)
        assert final["status"] == RunStatus.SUCCEEDED.value

        # Reconnect with Last-Event-ID: 1 -> replays only seq > 1 including `done`.
        replay = await http.get(
            f"/v1/runs/{run_id}/events",
            headers={**headers, "Last-Event-ID": "1"},
        )
        assert replay.status_code == 200
        assert "id: 1\n" not in replay.text
        assert "event: done" in replay.text
        assert "完整保留的回复" in replay.text

        msgs = await http.get("/v1/threads/u5:c1/messages", headers=headers)
        assert msgs.status_code == 200
        items = msgs.json()["messages"]
        assert [m["role"] for m in items] == ["user", "assistant"]
        assert items[1]["parts"][0]["text"] == "这是断线重连后依然完整保留的回复。"

    await runtime.aclose()
    assert settler.calls and settler.calls[0][1] == "commit"


@pytest.mark.anyio
async def test_s1_idempotent_client_turn_and_multitask_strategies(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "agent_assertion_secret", _TEST_SECRET)
    model = _RecordingModel(
        responses=[AIMessage(content="第一轮"), AIMessage(content="打断后的第二轮")],
        delay_s=0.25,
    )
    app, _saver, runtime = _build_test_app(model)
    headers = {"X-Agent-Assertion": _make_assertion(uid=6, role="user")}

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
        r1 = await http.post(
            "/v1/threads/u6:c2/runs",
            json={"message": "第一句", "client_turn_id": "dup-key"},
            headers=headers,
        )
        assert r1.status_code == 202
        assert r1.json()["created"] is True
        run1_id = r1.json()["run"]["run_id"]

        # Same client_turn_id returns existing run idempotently.
        r_dup = await http.post(
            "/v1/threads/u6:c2/runs",
            json={"message": "第一句", "client_turn_id": "dup-key"},
            headers=headers,
        )
        assert r_dup.status_code == 202
        assert r_dup.json()["created"] is False
        assert r_dup.json()["run"]["run_id"] == run1_id

        # Different turn while active with reject -> 409.
        r_conflict = await http.post(
            "/v1/threads/u6:c2/runs",
            json={"message": "并发冲突", "client_turn_id": "other-key"},
            headers=headers,
        )
        assert r_conflict.status_code == 409

        # Different turn with interrupt -> cancels run1 and launches run2.
        r_interrupt = await http.post(
            "/v1/threads/u6:c2/runs",
            json={
                "message": "打断重发",
                "client_turn_id": "interrupt-key",
                "multitask_strategy": "interrupt",
            },
            headers=headers,
        )
        assert r_interrupt.status_code == 202
        run2_id = r_interrupt.json()["run"]["run_id"]
        assert run2_id != run1_id

        final1 = await _wait_terminal(http, run1_id, headers)
        final2 = await _wait_terminal(http, run2_id, headers)
        assert final1["status"] == RunStatus.CANCELLED.value
        assert final2["status"] == RunStatus.SUCCEEDED.value

    await runtime.aclose()


@pytest.mark.anyio
async def test_s1_cancel_and_failure_trigger_refund_settlement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "agent_assertion_secret", _TEST_SECRET)
    settler = _RecordingSettler()
    model = _RecordingModel(
        responses=[AIMessage(content="慢"), AIMessage(content="不会到达")],
        delay_s=0.3,
        fail_on_call=1,
    )
    app, _saver, runtime = _build_test_app(model, settler=settler)
    headers = {"X-Agent-Assertion": _make_assertion(uid=7, role="user")}

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
        r_slow = await http.post(
            "/v1/threads/u7:c1/runs",
            json={"message": "会被取消"},
            headers=headers,
        )
        run_cancel_id = r_slow.json()["run"]["run_id"]
        await asyncio.sleep(0.05)
        cancelled = await http.post(f"/v1/runs/{run_cancel_id}/cancel", headers=headers)
        assert cancelled.status_code == 200
        assert cancelled.json()["status"] == RunStatus.CANCELLED.value

        model.delay_s = 0.0
        model.cursor = 1
        r_fail = await http.post(
            "/v1/threads/u7:c2/runs",
            json={"message": "会报错"},
            headers=headers,
        )
        run_fail_id = r_fail.json()["run"]["run_id"]
        failed = await _wait_terminal(http, run_fail_id, headers)
        assert failed["status"] == RunStatus.FAILED.value
        assert failed["error_code"] == "RuntimeError"

    await runtime.aclose()
    outcomes = {rid: outcome for rid, outcome, _ in settler.calls}
    assert outcomes[run_cancel_id] == "refund"
    assert outcomes[run_fail_id] == "refund"


@pytest.mark.anyio
async def test_s1_hitl_proposal_id_binding_and_resume(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "agent_assertion_secret", _TEST_SECRET)
    seen_auth: list[str] = []
    model = _RecordingModel(
        responses=[
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "id": "del_42",
                        "name": "admin_delete_records",
                        "args": {"resource": "article", "ids": [42]},
                    }
                ],
            ),
            AIMessage(content="文章 #42 已永久删除。"),
        ]
    )
    app, saver, runtime = _build_test_app(model, seen_auth=seen_auth)
    headers = {"X-Agent-Assertion": _make_assertion(uid=1, role="admin", delegation="ADM_TOK")}

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
        r = await http.post(
            "/v1/threads/u1:c7/runs",
            json={"message": "删除文章 42"},
            headers=headers,
        )
        run1_id = r.json()["run"]["run_id"]
        interrupted = await _wait_terminal(http, run1_id, headers)
        assert interrupted["status"] == RunStatus.INTERRUPTED.value
        proposal_id = interrupted["proposal_id"]
        assert proposal_id and proposal_id.startswith("prop_")

        msgs = (await http.get("/v1/threads/u1:c7/messages", headers=headers)).json()["messages"]
        assert any(
            part["type"] == "approval_card" and part["data"]["proposal_id"] == proposal_id
            for m in msgs
            for part in m["parts"]
        )

        # Wrong proposal_id rejected with 409.
        bad = await http.post(
            f"/v1/runs/{run1_id}/resume",
            json={"proposal_id": "prop_wrong", "decision": "approve"},
            headers=headers,
        )
        assert bad.status_code == 409

        # Correct proposal_id executes and produces final reply.
        good = await http.post(
            f"/v1/runs/{run1_id}/resume",
            json={"proposal_id": proposal_id, "decision": "approve"},
            headers=headers,
        )
        assert good.status_code == 202
        run2_id = good.json()["run"]["run_id"]
        done = await _wait_terminal(http, run2_id, headers)
        assert done["status"] == RunStatus.SUCCEEDED.value

        # Duplicate resume rejected with 409.
        dup = await http.post(
            f"/v1/runs/{run1_id}/resume",
            json={"proposal_id": proposal_id, "decision": "approve"},
            headers=headers,
        )
        assert dup.status_code == 409

    await runtime.aclose()
    assert seen_auth and seen_auth[0] == "Bearer ADM_TOK"
    _assert_zero_secrets_in_checkpoints(saver, "ADM_TOK")


@pytest.mark.anyio
async def test_s1_rewind_removes_turn_from_projection_and_checkpoint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "agent_assertion_secret", _TEST_SECRET)
    model = _RecordingModel(
        responses=[
            AIMessage(content="记住了 BLUE-CAT"),
            AIMessage(content="记住了 RED-DOG"),
            AIMessage(content="只看到 BLUE-CAT"),
        ]
    )
    app, _saver, runtime = _build_test_app(model)
    headers = {"X-Agent-Assertion": _make_assertion(uid=8, role="user")}

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
        r1 = await http.post(
            "/v1/threads/u8:c3/runs",
            json={"message": "暗号一是 BLUE-CAT"},
            headers=headers,
        )
        await _wait_terminal(http, r1.json()["run"]["run_id"], headers)

        r2 = await http.post(
            "/v1/threads/u8:c3/runs",
            json={"message": "暗号二是 RED-DOG"},
            headers=headers,
        )
        await _wait_terminal(http, r2.json()["run"]["run_id"], headers)

        msgs = (await http.get("/v1/threads/u8:c3/messages", headers=headers)).json()["messages"]
        assert len(msgs) == 4
        turn2_user_msg_id = msgs[2]["message_id"]

        rw = await http.post(
            "/v1/threads/u8:c3/rewind",
            json={"before_message_id": turn2_user_msg_id},
            headers=headers,
        )
        assert rw.status_code == 200
        assert rw.json()["removed_messages"] == 2
        assert rw.json()["removed_checkpoint_messages"] >= 2

        msgs_after = (await http.get("/v1/threads/u8:c3/messages", headers=headers)).json()[
            "messages"
        ]
        assert len(msgs_after) == 2

        r3 = await http.post(
            "/v1/threads/u8:c3/runs",
            json={"message": "你还记得什么暗号？"},
            headers=headers,
        )
        await _wait_terminal(http, r3.json()["run"]["run_id"], headers)

    await runtime.aclose()
    third_prompt_text = "\n".join(model.seen_prompts[2])
    assert "BLUE-CAT" in third_prompt_text
    assert "RED-DOG" not in third_prompt_text


@pytest.mark.anyio
async def test_s2_rewind_by_client_turn_id_and_message_projection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "agent_assertion_secret", _TEST_SECRET)
    model = _RecordingModel(
        responses=[
            AIMessage(content="记住第一轮"),
            AIMessage(content="记住第二轮"),
            AIMessage(content="只记得第一轮"),
        ]
    )
    app, _saver, runtime = _build_test_app(model)
    headers = {"X-Agent-Assertion": _make_assertion(uid=9, role="user")}

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
        r1 = await http.post(
            "/v1/threads/u9:c1/runs",
            json={"message": "第一轮内容 ALPHA", "client_turn_id": "turn-1"},
            headers=headers,
        )
        await _wait_terminal(http, r1.json()["run"]["run_id"], headers)

        r2 = await http.post(
            "/v1/threads/u9:c1/runs",
            json={"message": "第二轮内容 BETA", "client_turn_id": "turn-2"},
            headers=headers,
        )
        await _wait_terminal(http, r2.json()["run"]["run_id"], headers)

        msgs = (await http.get("/v1/threads/u9:c1/messages", headers=headers)).json()["messages"]
        assert len(msgs) == 4
        assert msgs[0]["client_turn_id"] == "turn-1"
        assert msgs[2]["client_turn_id"] == "turn-2"

        rw = await http.post(
            "/v1/threads/u9:c1/rewind",
            json={"client_turn_id": "turn-2"},
            headers=headers,
        )
        assert rw.status_code == 200
        assert rw.json()["removed_messages"] == 2
        assert rw.json()["removed_checkpoint_messages"] >= 2

        # Rewinding the same client_turn_id again is idempotent (0 removed).
        rw_again = await http.post(
            "/v1/threads/u9:c1/rewind",
            json={"client_turn_id": "turn-2"},
            headers=headers,
        )
        assert rw_again.status_code == 200
        assert rw_again.json()["removed_messages"] == 0

        r3 = await http.post(
            "/v1/threads/u9:c1/runs",
            json={"message": "你还记得什么？", "client_turn_id": "turn-3"},
            headers=headers,
        )
        await _wait_terminal(http, r3.json()["run"]["run_id"], headers)

    await runtime.aclose()
    third_prompt_text = "\n".join(model.seen_prompts[2])
    assert "ALPHA" in third_prompt_text
    assert "BETA" not in third_prompt_text


@pytest.mark.anyio
async def test_s1_cross_user_thread_and_run_isolation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "agent_assertion_secret", _TEST_SECRET)
    model = _RecordingModel(responses=[AIMessage(content="私密回答")])
    app, _saver, runtime = _build_test_app(model)
    user1_headers = {"X-Agent-Assertion": _make_assertion(uid=11, role="user")}
    user2_headers = {"X-Agent-Assertion": _make_assertion(uid=22, role="user")}

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
        r = await http.post(
            "/v1/threads/u11:c9/runs",
            json={"message": "我的秘密"},
            headers=user1_headers,
        )
        assert r.status_code == 202
        run_id = r.json()["run"]["run_id"]
        await _wait_terminal(http, run_id, user1_headers)

        assert (await http.get(f"/v1/runs/{run_id}", headers=user2_headers)).status_code == 403
        assert (
            await http.get(f"/v1/runs/{run_id}/events", headers=user2_headers)
        ).status_code == 403
        assert (
            await http.post(f"/v1/runs/{run_id}/cancel", headers=user2_headers)
        ).status_code == 403
        assert (
            await http.get("/v1/threads/u11:c9/messages", headers=user2_headers)
        ).status_code == 403
        assert (
            await http.delete("/v1/threads/u11:c9", headers=user2_headers)
        ).status_code == 403

    await runtime.aclose()


@pytest.mark.anyio
async def test_s1_http_settler_signs_hmac_and_retries_5xx() -> None:
    attempts: list[tuple[str, str, bytes]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        sig = request.headers.get("X-Internal-Signature", "")
        ts = request.headers.get("X-Internal-Timestamp", "")
        attempts.append((request.url.path, sig, ts, request.content))
        if len(attempts) == 1:
            return httpx.Response(503, json={"ok": False})
        return httpx.Response(200, json={"data": {"status": "refunded", "refunded": True}})

    settler = HttpRunSettler(
        base_url="http://mock-rust.local",
        secret=_TEST_SECRET,
        transport=httpx.MockTransport(_handler),
        retry_delays=(0.01,),
    )
    run = RunRecord(run_id="run_test123456", thread_id="u5:c42", owner_uid=5)
    await settler.settle(run, outcome="refund", preview="failed")

    assert len(attempts) == 2
    path, sig, ts, raw_body = attempts[1]
    assert path == "/api/v1/internal/runs/run_test123456/settle"
    assert ts.isdigit()
    assert sig == sign_internal_body(raw_body, secret=_TEST_SECRET, timestamp=ts)
    assert b'"outcome":"refund"' in raw_body
    assert b'"conversation_id":42' in raw_body


def test_h2_settler_uses_dedicated_run_settle_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    from agent.v2.runs.settler import _settlement_secret

    monkeypatch.setattr(settings, "agent_assertion_secret", "assertion-only-secret")
    monkeypatch.setattr(settings, "run_settle_secret", "dedicated-run-settle-secret")
    assert _settlement_secret() == "dedicated-run-settle-secret"

    monkeypatch.setattr(settings, "run_settle_secret", "")
    assert _settlement_secret() == ""


def test_m3_validate_edited_action_blocks_tool_swap_and_target_tampering() -> None:
    from agent.v2.runs.manager import validate_edited_action
    from agent.v2.runs.models import InvalidEditActionError

    pending_interrupt = {
        "action_requests": [
            {
                "name": "admin_reply_comment",
                "args": {"comment_id": 42, "content": "原定回复内容"},
            }
        ]
    }
    # Editing non-locked text content while preserving target ID succeeds.
    ok = validate_edited_action(
        pending_interrupt,
        {"name": "admin_reply_comment", "args": {"comment_id": 42, "content": "润色后的回复"}},
    )
    assert ok == {
        "name": "admin_reply_comment",
        "args": {"comment_id": 42, "content": "润色后的回复"},
    }

    # Swapping tool name is rejected.
    with pytest.raises(InvalidEditActionError):
        validate_edited_action(
            pending_interrupt,
            {"name": "admin_delete_records", "args": {"resource": "article", "ids": [1]}},
        )

    # Mutating locked target ID is rejected.
    with pytest.raises(InvalidEditActionError):
        validate_edited_action(
            pending_interrupt,
            {"name": "admin_reply_comment", "args": {"comment_id": 99, "content": "改目标"}},
        )

    # Injecting a new locked authority field is rejected.
    with pytest.raises(InvalidEditActionError):
        validate_edited_action(
            pending_interrupt,
            {
                "name": "admin_reply_comment",
                "args": {"comment_id": 42, "content": "注入角色", "role": "admin"},
            },
        )


def test_l5_redaction_strips_saudade_oauth_tokens() -> None:
    from agent.v2.redaction import redact_with_report

    sample = (
        "leaked access saudade_oa_eyJ0eXAiOiJhY2Nlc3MifQ.abcdef1234567890 "
        "and refresh saudade_or_eyJ0eXAiOiJyZWZyZXNoIn0.fedcba0987654321"
    )
    report = redact_with_report(sample)
    assert "saudade_oa_" not in report.text
    assert "saudade_or_" not in report.text
    assert report.count >= 2
    assert "saudade_oauth" in report.rules
