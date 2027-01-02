"""Tests for article-link grounding guard, checkpoint compaction, pooled OTLP, and fast run seq."""

from __future__ import annotations

import importlib.util
import sys
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
from typing import Any

import pytest
from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
from langchain_core.messages import AIMessage

from agent.v2.graph import build_graph
from agent.v2.grounding import (
    extract_article_url_ids,
    extract_page_article_ids,
    extract_verified_article_ids,
    find_unverified_article_ids,
    verify_unverified_article_links,
)
from agent.v2.observability import (
    _get_otlp_http_client,
    build_otlp_payload,
    close_otlp_http_client,
)
from agent.v2.runs.manager import RunManager
from agent.v2.runs.models import CreateRunRequest, RunStatus
from agent.v2.runs.store import InMemoryRunStore, PostgresRunStore
from agent.v2.state import CallerIdentity, Role
from config.settings import settings


class _ToolBindableFake(FakeMessagesListChatModel):
    def bind_tools(self, tools: Any, **kwargs: Any) -> Any:
        return self


def _load_pg_retention() -> Any:
    path = Path(__file__).resolve().parents[2] / "scripts" / "ops" / "pg_checkpoint_retention.py"
    spec = importlib.util.spec_from_file_location("pg_checkpoint_retention_test", path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["pg_checkpoint_retention_test"] = mod
    spec.loader.exec_module(mod)
    return mod


def test_grounding_extraction_and_unverified_detection() -> None:
    assert extract_article_url_ids("请看 /article/12 和 /article/34#sec 与 /article/12") == [12, 34]
    verified = extract_verified_article_ids("- [#42 Rust 指南](/article/42)\n文章 #55 已更新")
    assert verified == {42, 55}
    page_ids = extract_page_article_ids({"article_id": 7, "url": "/article/7"})
    assert page_ids == {7}
    assert find_unverified_article_ids("见 /article/42 和 /article/999", verified | page_ids) == [
        999
    ]


@pytest.mark.anyio
async def test_verify_unverified_article_links_distinguishes_404_200_and_error() -> None:
    async def _checker(aid: int) -> bool | None:
        if aid == 100:
            return True
        if aid == 404:
            return False
        raise RuntimeError("transient network error")

    missing = await verify_unverified_article_links([100, 404, 500], _checker)
    assert missing == [404]


@pytest.mark.anyio
async def test_run_manager_appends_dead_link_notice_on_hallucinated_404(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "trace_dir", str(tmp_path))
    store = InMemoryRunStore()
    caller = CallerIdentity(uid=1, role=Role.VISITOR, conversation_id=88)

    async def _checker(aid: int) -> bool | None:
        return aid == 42

    manager = RunManager(
        store=store,
        graph_builder=lambda c: build_graph(
            model=_ToolBindableFake(
                responses=[
                    AIMessage(
                        content="推荐阅读 [有效](/article/42) 与 [幻觉](/article/99999)。"
                    )
                ]
            ),
            tools=[],
            role=c.role,
            enable_summarization=False,
        ),
        article_exists_check=_checker,
    )
    run, created = await manager.create_chat_run(
        caller,
        CreateRunRequest(
            message="推荐文章",
            page_context={"article_id": 42, "url": "/article/42"},
        ),
    )
    assert created is True
    events = [ev async for ev in manager.subscribe(run.run_id)]
    done_events = [e for e in events if e.event_type == "done"]
    assert len(done_events) == 1
    final_reply = done_events[0].payload["reply"]
    assert "/article/99999" in final_reply
    assert "暂不可访问" in final_reply
    assert "/article/42` 暂不可访问" not in final_reply
    await manager.aclose()


@pytest.mark.anyio
async def test_postgres_run_store_append_event_caches_seq_without_for_update() -> None:
    queries: list[str] = []

    class _FakeCur:
        def __init__(self, row: dict[str, Any]) -> None:
            self._row = row

        async def fetchone(self) -> dict[str, Any]:
            return self._row

    class _FakeConn:
        async def execute(self, sql: str, params: Any = None) -> _FakeCur:
            norm = " ".join(sql.split())
            queries.append(norm)
            if "SELECT COALESCE(MAX(seq)" in norm:
                return _FakeCur({"s": 0})
            if "INSERT INTO agent_run_event" in norm:
                run_id, seq, ev_type, _payload = params
                return _FakeCur(
                    {
                        "run_id": run_id,
                        "seq": seq,
                        "event_type": ev_type,
                        "payload": {},
                        "created_at": "2027-01-02T00:00:00Z",
                    }
                )
            return _FakeCur(
                {
                    "run_id": "run_1",
                    "thread_id": "u1:c1",
                    "owner_uid": 1,
                    "actor_kind": "user",
                    "trigger": "chat",
                    "status": "succeeded",
                    "usage": {},
                    "created_at": "2027-01-02T00:00:00Z",
                }
            )

    class _FakePool:
        @asynccontextmanager
        async def connection(self) -> Any:
            yield _FakeConn()

    store = PostgresRunStore(_FakePool())
    e1 = await store.append_event("run_1", "token", {"text": "a"})
    e2 = await store.append_event("run_1", "token", {"text": "b"})
    e3 = await store.append_event("run_1", "done", {"reply": "ab"})
    assert [e1.seq, e2.seq, e3.seq] == [1, 2, 3]
    assert sum(1 for q in queries if "MAX(seq)" in q) == 1
    assert not any("FOR UPDATE" in q for q in queries)
    assert "run_1" in store._run_seqs

    await store.update_run("run_1", status=RunStatus.SUCCEEDED)
    assert "run_1" not in store._run_seqs


@pytest.mark.anyio
async def test_otlp_client_is_pooled_and_emits_unverified_links_attr() -> None:
    c1 = await _get_otlp_http_client(3.0)
    c2 = await _get_otlp_http_client(3.0)
    assert c1 is c2
    await close_otlp_http_client()
    assert c1.is_closed

    payload = build_otlp_payload(
        {
            "trace_id": "1234567890abcdef",
            "duration_ms": 100,
            "unverified_article_links": [999, 888],
        }
    )
    root_attrs = {
        a["key"]: a["value"]
        for a in payload["resourceSpans"][0]["scopeSpans"][0]["spans"][0]["attributes"]
    }
    assert root_attrs["saudade.unverified_article_links"] == {"stringValue": "999,888"}


def test_compact_active_threads_skips_busy_and_prunes_idle() -> None:
    mod = _load_pg_retention()
    executed: list[str] = []

    class _FakeCur:
        def __init__(self, rows: list[Any] | None = None, rowcount: int = 0) -> None:
            self._rows = rows or []
            self.rowcount = rowcount

        def fetchone(self) -> Any:
            return self._rows[0] if self._rows else None

        def fetchall(self) -> list[Any]:
            return list(self._rows)

    class _FakeConn:
        @contextmanager
        def transaction(self) -> Any:
            yield self

        def execute(self, sql: str, params: Any = None) -> _FakeCur:
            _ = params
            norm = " ".join(sql.split())
            executed.append(norm)
            if "to_regclass" in norm:
                return _FakeCur([(True,)])
            if "FROM agent_run WHERE status IN" in norm:
                return _FakeCur([("u1:busy",)])
            if "HAVING count(*) >" in norm:
                return _FakeCur([("u1:busy", "", 40), ("u1:idle", "", 50)])
            if "DELETE FROM checkpoints" in norm:
                return _FakeCur(rowcount=34)
            if "DELETE FROM checkpoint_writes" in norm:
                return _FakeCur(rowcount=60)
            if "DELETE FROM checkpoint_blobs" in norm:
                return _FakeCur(rowcount=25)
            return _FakeCur()

    res = mod.compact_active_threads(_FakeConn(), keep_per_thread=16, apply=True)
    assert res["candidates"] == 1
    assert res["skipped_busy"] == 1
    assert res["prunable_checkpoints"] == 34
    assert res["applied"] == {
        "compacted_threads": 1,
        "deleted_checkpoints": 34,
        "deleted_writes": 60,
        "deleted_blobs": 25,
    }
    assert any("jsonb_each_text" in q for q in executed)
