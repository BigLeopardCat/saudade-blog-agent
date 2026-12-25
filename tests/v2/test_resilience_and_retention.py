"""Tests for M2.1 SSE resilience/backpressure/pooling and M2.2 PG checkpoint retention."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import sys
import time
from collections.abc import AsyncIterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import jwt
import pytest
from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
from langchain_core.messages import AIMessage

from agent.main import create_app
from agent.v2.client import BlogV1Client
from agent.v2.router import ChatSlotPool, V2Runtime, _stream_graph
from agent.v2.state import CallerIdentity, Role
from config.settings import settings
from models.llm import get_llm


class _ToolBindableModel(FakeMessagesListChatModel):
    def bind_tools(self, tools: Any, **kwargs: Any) -> Any:
        return self


class _SlowStallModel(_ToolBindableModel):
    delay_s: float = 0.5

    async def _agenerate(self, messages: Any, stop: Any = None, **kwargs: Any) -> Any:
        await asyncio.sleep(self.delay_s)
        return await super()._agenerate(messages, stop=stop, **kwargs)


def _load_pg_retention() -> Any:
    path = Path(__file__).resolve().parents[2] / "scripts" / "ops" / "pg_checkpoint_retention.py"
    spec = importlib.util.spec_from_file_location("pg_checkpoint_retention", path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["pg_checkpoint_retention"] = mod
    spec.loader.exec_module(mod)
    return mod


def _mint_assertion(secret: str, uid: int = 7, role: str = "visitor") -> str:
    return jwt.encode(
        {"sub": str(uid), "role": role, "aud": "agent", "exp": int(time.time()) + 60},
        secret,
        algorithm="HS256",
    )


def test_chat_slot_pool_rejects_when_full_and_releases_idempotently() -> None:
    pool = ChatSlotPool(2)
    l1 = pool.try_acquire()
    l2 = pool.try_acquire()
    assert l1 is not None and l2 is not None
    assert pool.in_use == 2 and pool.available == 0
    assert pool.try_acquire() is None

    l1.release()
    l1.release()  # idempotent
    assert pool.in_use == 1 and pool.available == 1
    l2.release()
    assert pool.in_use == 0 and pool.available == 2


@pytest.mark.anyio
async def test_sse_returns_429_when_slots_exhausted_and_releases_zero_leak(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret = "test-secret-for-slots-32bytes-min!!"
    monkeypatch.setattr(settings, "agent_assertion_secret", secret)
    monkeypatch.setattr(settings, "trace_dir", str(tmp_path))
    monkeypatch.setattr(settings, "max_concurrent_streams", 1)

    app = create_app()
    token = _mint_assertion(secret)

    async with app.router.lifespan_context(app):
        runtime = V2Runtime(
            model_factory=lambda: _ToolBindableModel(responses=[AIMessage(content="ok")]),
            semantic_search=lambda _q, _k: [],
            slot_pool=app.state.chat_slots,
        )
        app.state.v2_runtime = runtime
        app.state.run_manager = runtime.run_manager
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as cli:
            # Hold the only slot manually to assert immediate HTTP 429 backpressure.
            held = app.state.chat_slots.try_acquire()
            assert held is not None
            health_busy = (await cli.get("/health")).json()
            assert health_busy["dials"]["chat_slots_in_use"] == 1
            assert health_busy["dials"]["chat_slots_max"] == 1

            r429 = await cli.post(
                "/v1/threads/u7:c10/runs",
                headers={"X-Agent-Assertion": token},
                json={"message": "hi"},
            )
            assert r429.status_code == 429
            held.release()

            # Normal turn acquires & releases cleanly back to 0.
            r202 = await cli.post(
                "/v1/threads/u7:c10/runs",
                headers={"X-Agent-Assertion": token},
                json={"message": "hi"},
            )
            assert r202.status_code == 202
            run_id = r202.json()["run"]["run_id"]
            ev = await cli.get(
                f"/v1/runs/{run_id}/events",
                headers={"X-Agent-Assertion": token},
            )
            assert ev.status_code == 200
            assert "event: done" in ev.text
            health_free = (await cli.get("/health")).json()
            assert health_free["dials"]["chat_slots_in_use"] == 0
        await runtime.aclose()


@pytest.mark.anyio
async def test_stream_idle_timeout_emits_error_closes_graph_and_releases_slot(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "trace_dir", str(tmp_path))
    monkeypatch.setattr(settings, "stream_idle_timeout", 0.05)
    monkeypatch.setattr(settings, "stream_total_timeout", 5.0)

    pool = ChatSlotPool(1)
    lease = pool.try_acquire()
    assert lease is not None

    caller = CallerIdentity(uid=5, role=Role.VISITOR, delegation_token="", conversation_id=55)
    runtime = V2Runtime(
        model_factory=lambda: _SlowStallModel(delay_s=0.4, responses=[AIMessage(content="late")]),
        semantic_search=lambda _q, _k: [],
    )

    frames = [
        frame
        async for frame in _stream_graph(
            runtime,
            caller,
            {"messages": []},
            kind="stream",
            message_preview="timeout test",
            slot_lease=lease,
        )
    ]
    joined = "".join(frames)
    assert "event: accepted" in joined
    assert "event: error" in joined
    assert "TimeoutError" in joined
    assert pool.in_use == 0

    def _read_trace() -> dict[str, Any]:
        files = list(tmp_path.rglob("v2-traces.jsonl"))
        assert len(files) == 1
        data: dict[str, Any] = json.loads(files[0].read_text(encoding="utf-8").strip())
        return data

    row = _read_trace()
    assert row["status"] == "error"
    assert "stream_idle_timeout" in str(row["error"])


@pytest.mark.anyio
async def test_blog_v1_client_pools_connections_and_retries_only_get() -> None:
    attempts = {"get": 0, "post": 0}

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            attempts["get"] += 1
            if attempts["get"] == 1:
                raise httpx.ConnectError("transient reset")
            return httpx.Response(200, json={"data": {"ok": True}})
        attempts["post"] += 1
        raise httpx.ConnectError("must not retry write")

    client = BlogV1Client(
        base_url="http://127.0.0.1:3000",
        transport=httpx.MockTransport(handler),
    )
    try:
        res_get = await client.get("/api/v1/public/overview")
        assert res_get.ok is True
        assert attempts["get"] == 2

        first_http_client = client._client
        res_post = await client.post("/api/v1/me/favorites", json_body={"article_id": 1})
        assert res_post.ok is False
        assert res_post.status == 503
        assert attempts["post"] == 1
        assert client._client is first_http_client
    finally:
        await client.aclose()
        assert client._client is None


def test_get_llm_sets_graded_timeout_and_bounded_retries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "llm_provider", "opencode")
    monkeypatch.setattr(settings, "opencode_api_key", "sk-test-fake")
    monkeypatch.setattr(settings, "opencode_model", "deepseek-v4.1-flash")
    monkeypatch.setattr(settings, "llm_timeout", 45.0)

    llm = get_llm()
    assert llm.max_retries == 2
    assert isinstance(llm.request_timeout, httpx.Timeout)
    assert llm.request_timeout.connect == 10.0
    assert llm.request_timeout.read == 45.0


def test_pg_checkpoint_retention_plan_and_empty_dsn(capsys: pytest.CaptureFixture[str]) -> None:
    mod = _load_pg_retention()
    now = datetime(2026, 12, 13, 4, 45, tzinfo=UTC)
    cutoff = now - timedelta(days=30)

    rows = [
        ("t_old_1", 10, now - timedelta(days=45), 0),
        ("t_old_2", 5, now - timedelta(days=31), 0),
        ("t_boundary", 3, cutoff, 0),
        ("t_recent", 8, now - timedelta(days=2), 0),
        ("t_undated", 2, None, 2),
    ]
    plan = mod.build_plan_from_rows(rows, cutoff=cutoff, keep_days=30, max_threads=1)
    assert plan.total_threads == 5
    assert [c.thread_id for c in plan.candidates] == ["t_old_1"]
    assert plan.deferred_count == 1
    assert plan.undated_threads == 1

    # Empty DSN exits cleanly with status=skipped.
    rc = mod.main(["--dsn", "", "--json"])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "skipped"


def test_pg_checkpoint_delete_rechecks_freshness_in_transaction() -> None:
    mod = _load_pg_retention()
    cutoff = datetime(2026, 11, 13, 0, 0, tzinfo=UTC)
    executed: list[tuple[str, Any]] = []

    class _FakeCursor:
        def __init__(self, row: tuple[Any, ...] | None = None, rowcount: int = 0) -> None:
            self._row = row
            self.rowcount = rowcount

        def fetchone(self) -> tuple[Any, ...] | None:
            return self._row

    class _FakeConn:
        def __init__(self, is_fresh: bool) -> None:
            self.is_fresh = is_fresh

        @contextmanager
        def transaction(self) -> Any:
            yield

        def execute(self, sql: str, params: Any = ()) -> _FakeCursor:
            executed.append((sql.strip().splitlines()[0], params))
            if "SELECT EXISTS" in sql:
                return _FakeCursor(row=(self.is_fresh,))
            return _FakeCursor(rowcount=3)

    # 1. Freshly resumed thread must be skipped without any DELETE.
    res_fresh = mod._delete_expired_thread(
        _FakeConn(is_fresh=True), "t_resumed", cutoff, ("checkpoint_writes", "checkpoints")
    )
    assert res_fresh is None
    assert not any(sql.startswith("DELETE") for sql, _ in executed)

    # 2. Truly expired thread deletes across all provided tables.
    executed.clear()
    res_expired = mod._delete_expired_thread(
        _FakeConn(is_fresh=False), "t_old", cutoff, ("checkpoint_writes", "checkpoints")
    )
    assert res_expired == {"checkpoint_writes": 3, "checkpoints": 3}


@pytest.mark.anyio
async def test_stream_graph_releases_slot_when_client_closes_early(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "trace_dir", str(tmp_path))
    pool = ChatSlotPool(1)
    lease = pool.try_acquire()
    assert lease is not None

    caller = CallerIdentity(uid=6, role=Role.VISITOR, delegation_token="", conversation_id=66)
    runtime = V2Runtime(
        model_factory=lambda: _ToolBindableModel(responses=[AIMessage(content="hello")]),
        semantic_search=lambda _q, _k: [],
    )
    stream: AsyncIterator[str] = _stream_graph(
        runtime,
        caller,
        {"messages": []},
        kind="stream",
        message_preview="close early",
        slot_lease=lease,
    )
    assert "accepted" in await anext(stream)
    await stream.aclose()  # type: ignore[attr-defined]
    assert pool.in_use == 0
