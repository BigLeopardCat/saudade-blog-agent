"""Contract tests for v2 public Markdown tools and HMAC RAG incremental webhook."""

from __future__ import annotations

import hashlib
import hmac
import json

import httpx
import pytest

from agent.v2.client import BlogV1Client
from agent.v2.persistence import passes_relevance_gate
from agent.v2.rag_sync import RagWebhookEvent, handle_rag_event, verify_signature
from agent.v2.state import Role
from agent.v2.tools.public import build_public_tools, extract_section


def _mock_client(handler: object) -> BlogV1Client:
    return BlogV1Client(
        base_url="http://blog.test",
        transport=httpx.MockTransport(handler),  # type: ignore[arg-type]
    )


@pytest.mark.anyio
async def test_search_and_read_article_return_clean_markdown() -> None:
    long_body = (
        "# 第一章\n背景介绍。\n\n## 核心实现\n这里讲 Tokio 调度器。\n\n## 总结\n完结。"
        + ("填充" * 3500)
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v1/public/articles":
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "id": 42,
                            "title": "深入理解 Rust 异步",
                            "summary": "剖析 Future 与 Tokio 调度",
                            "url": "/article/42",
                            "category": {"id": 1, "name": "Rust"},
                            "tags": ["Rust", "Tokio"],
                            "is_top": True,
                            "stats": {"views": 1280, "likes": 45, "favorites": 12, "comments": 3},
                        }
                    ],
                    "meta": {"total": 1, "page": 1, "page_size": 5},
                },
            )
        if request.url.path == "/api/v1/public/articles/42":
            return httpx.Response(
                200,
                json={
                    "data": {
                        "id": 42,
                        "title": "深入理解 Rust 异步",
                        "summary": "剖析 Future 与 Tokio 调度",
                        "url": "/article/42",
                        "category": {"id": 1, "name": "Rust"},
                        "tags": ["Rust"],
                        "is_top": True,
                        "stats": {"views": 1280, "likes": 45, "favorites": 12, "comments": 3},
                        "content": long_body,
                        "headings": [
                            {"level": 1, "title": "第一章"},
                            {"level": 2, "title": "核心实现"},
                            {"level": 2, "title": "总结"},
                        ],
                    }
                },
            )
        return httpx.Response(404, json={"error": {"code": "not_found", "message": "not found"}})

    tools = {t.name: t for t in build_public_tools(_mock_client(handler))}

    search_out = await tools["search_articles"].ainvoke({"query": "Rust", "sort_by": "views"})
    assert "[#42 深入理解 Rust 异步](/article/42)" in search_out
    assert "浏览 1280" in search_out
    assert "document_revision" not in search_out  # No internal protocol noise!

    outline_out = await tools["read_article"].ainvoke({"article_id": 42, "mode": "auto"})
    assert "目录" in outline_out
    assert "核心实现" in outline_out

    section_out = await tools["read_article"].ainvoke(
        {"article_id": 42, "section_title": "核心实现"}
    )
    assert "Tokio 调度器" in section_out


@pytest.mark.anyio
async def test_page_action_emits_client_action_artifact() -> None:
    visitor_tools = {
        t.name: t
        for t in build_public_tools(
            _mock_client(lambda r: httpx.Response(200)),
            role=Role.VISITOR,
            iot_enabled=True,
        )
    }
    for idx, (target, expected_path) in enumerate(
        [
            ("about", "/about"),
            ("/talk", "/talk"),
            ("/times", "/times"),
            ("/guestbook", "/guestbook"),
            ("/article/42", "/article/42"),
            ("/category/3", "/category/3"),
            ("/device-console", "/device-console/"),
            ("物联网控制台", "/device-console/"),
        ]
    ):
        res = await visitor_tools["page_action"].ainvoke(
            {
                "name": "page_action",
                "args": {"action": "navigate", "target": target},
                "id": f"p{idx}",
                "type": "tool_call",
            }
        )
        assert res.artifact == {"client_action": {"action": "navigate", "path": expected_path}}

    for idx, bad_target in enumerate(
        [
            "//evil.example",
            "/iot",
            "/admin/dashboard",
            "/articles",
            "/graph",
            "/dashboard/analytics",
        ]
    ):
        bad = await visitor_tools["page_action"].ainvoke(
            {
                "name": "page_action",
                "args": {"action": "navigate", "target": bad_target},
                "id": f"b{idx}",
                "type": "tool_call",
            }
        )
        assert bad.artifact == {}, f"{bad_target} should not emit client_action"
        assert "不支持" in bad.content or "无权" in bad.content

    no_iot_tools = {
        t.name: t
        for t in build_public_tools(
            _mock_client(lambda r: httpx.Response(200)),
            role=Role.VISITOR,
            iot_enabled=False,
        )
    }
    iot_disabled = await no_iot_tools["page_action"].ainvoke(
        {
            "name": "page_action",
            "args": {"action": "navigate", "target": "/device-console/"},
            "id": "p-iot-off",
            "type": "tool_call",
        }
    )
    assert iot_disabled.artifact == {}
    assert "未开启" in iot_disabled.content

    admin_tools = {
        t.name: t
        for t in build_public_tools(
            _mock_client(lambda r: httpx.Response(200)),
            role=Role.ADMIN,
            iot_enabled=True,
        )
    }
    admin_nav = await admin_tools["page_action"].ainvoke(
        {
            "name": "page_action",
            "args": {"action": "navigate", "target": "/dashboard/analytics"},
            "id": "p-admin",
            "type": "tool_call",
        }
    )
    assert admin_nav.artifact == {
        "client_action": {"action": "navigate", "path": "/dashboard/analytics"}
    }


def test_extract_section_ignores_code_fences() -> None:
    md = "## 开头\n```python\n## 假标题\n```\n真正内容\n## 下一节\n结束"
    section = extract_section(md, "开头")
    assert section is not None
    assert "真正内容" in section
    assert "下一节" not in section


@pytest.mark.anyio
async def test_rag_webhook_hmac_verification() -> None:
    import asyncio

    from agent.v2.rag_sync import clear_rag_worker, register_rag_worker

    secret = "test-webhook-secret-32-bytes-minimum"
    body = json.dumps(
        {"event": "upsert", "article_id": 42, "updated_at": "2026-12-12T19:00:00"}
    ).encode()
    ts = "1735000000"
    sig = (
        "sha256="
        + hmac.new(secret.encode(), f"{ts}.".encode("ascii") + body, hashlib.sha256).hexdigest()
    )

    assert verify_signature(body, sig, timestamp_header=ts, secret=secret, now_ts=1735000010)
    assert not verify_signature(
        body, sig, timestamp_header=ts, secret=secret, now_ts=1735000120
    )
    assert not verify_signature(
        body, sig, timestamp_header="", secret=secret, now_ts=1735000010
    )
    assert not verify_signature(
        body, "sha256=deadbeef", timestamp_header=ts, secret=secret, now_ts=1735000010
    )
    assert not verify_signature(body, sig, timestamp_header=ts, secret="", now_ts=1735000010)

    synced: list[int] = []

    class _DummyWorker:
        async def sync_once(self) -> None:
            synced.append(1)

    clear_rag_worker()
    res_no_worker = handle_rag_event(RagWebhookEvent(event="upsert", article_id=42))
    assert res_no_worker["status"] == "accepted"
    assert res_no_worker["refresh_scheduled"] is False

    register_rag_worker(_DummyWorker(), asyncio.get_running_loop())
    try:
        res = handle_rag_event(RagWebhookEvent(event="upsert", article_id=42))
        assert res["status"] == "accepted"
        assert res["article_id"] == 42
        assert res["refresh_scheduled"] is True
        await asyncio.sleep(0)
        assert synced == [1]
    finally:
        clear_rag_worker()


@pytest.mark.anyio
async def test_search_articles_prioritizes_hybrid_rag_with_section_path() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v1/public/articles":
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "id": 129,
                            "title": "RAG 设计",
                            "summary": "检索片段与证据完整性",
                            "url": "/article/129",
                            "category": {"id": 1, "name": "Agent"},
                            "tags": ["RAG"],
                            "is_top": False,
                            "stats": {"views": 88, "likes": 5, "favorites": 2, "comments": 1},
                        }
                    ],
                    "meta": {"total": 1, "page": 1, "page_size": 5},
                },
            )
        return httpx.Response(404)

    def fake_rag(query: str, limit: int) -> list[dict[str, object]]:
        _ = (query, limit)
        return [
            {
                "id": 129,
                "title": "RAG 设计",
                "section_path": "从检索候选回到原文",
                "snippet": "先用混合检索定位章节，再按坐标精读原文。",
                "scores": {"bm25": 9.2, "vector": 0.62},
            }
        ]

    tools = {
        t.name: t
        for t in build_public_tools(_mock_client(handler), semantic_search=fake_rag)
    }
    out = await tools["search_articles"].ainvoke({"query": "证据完整性怎么保证"})
    assert "命中章节：从检索候选回到原文" in out
    assert "先用混合检索定位章节" in out

    assert passes_relevance_gate({"vector": 0.62}) is True
    assert passes_relevance_gate({"vector": 0.35}) is False
    assert passes_relevance_gate({"bm25": 0.4}) is False
    assert passes_relevance_gate({"bm25": 0.8}) is True
    assert passes_relevance_gate({"bm25": 0.3, "vector": 0.61}) is False
    assert passes_relevance_gate({"bm25": 0.3, "vector": 0.62}) is True
    assert passes_relevance_gate({"bm25": 0.8, "vector": 0.53}) is False
    assert passes_relevance_gate({"bm25": 0.8, "vector": 0.54}) is True


def test_host_base_url_strips_public_suffix_for_internal_loopback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent.v2.client import _host_base_url
    from config.settings import settings

    monkeypatch.setattr(settings, "agent_admin_base", "http://127.0.0.1:3000")
    monkeypatch.setattr(settings, "blog_internal_api_base", "http://127.0.0.1:3000/api/public")
    assert _host_base_url() == "http://127.0.0.1:3000"

    monkeypatch.setattr(settings, "agent_admin_base", "")
    assert _host_base_url() == "http://127.0.0.1:3000"


def test_navigate_blocks_private_article_even_for_admin_and_blocks_bad_category() -> None:
    import asyncio

    import httpx

    from agent.v2.client import BlogV1Client
    from agent.v2.tools.public import _verify_article_navigation

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/api/v1/public/articles/1":
            return httpx.Response(404, json={"code": "not_found", "message": "not found"})
        if req.url.path == "/api/v1/admin/articles/1":
            return httpx.Response(
                200,
                json={"data": {"id": 1, "title": "内部草稿", "status": "private"}},
            )
        if req.url.path == "/api/v1/public/articles/142":
            return httpx.Response(
                200,
                json={"data": {"id": 142, "title": "Vibe Coding 实战", "status": "public"}},
            )
        if req.url.path == "/api/v1/public/site-overview":
            return httpx.Response(
                200,
                json={"data": {"taxonomy": {"categories": [{"id": 3, "name": "工程与思考"}]}}},
            )
        return httpx.Response(404, json={"code": "not_found"})

    async def _run() -> None:
        client = BlogV1Client(
            base_url="http://blog.test",
            transport=httpx.MockTransport(handler),
        )
        try:
            ok_priv, msg_priv = await _verify_article_navigation(
                client, "/article/1", is_admin=True, config=None
            )
            assert ok_priv is False
            assert "非公开状态" in msg_priv
            assert "/dashboard/notes/newnote/1" in msg_priv

            ok_pub, msg_pub = await _verify_article_navigation(
                client, "/article/142", is_admin=True, config=None
            )
            assert ok_pub is True
            assert "Vibe Coding 实战" in msg_pub

            ok_bad_cat, msg_bad_cat = await _verify_article_navigation(
                client, "/category/999", is_admin=False, config=None
            )
            assert ok_bad_cat is False
            assert "分类 #999 不存在" in msg_bad_cat

            ok_good_cat, msg_good_cat = await _verify_article_navigation(
                client, "/category/3", is_admin=False, config=None
            )
            assert ok_good_cat is True
            assert "工程与思考" in msg_good_cat
        finally:
            await client.aclose()

    asyncio.run(_run())

