"""Contract tests for v2 personal (3) & admin (8) tools and static role-scoped counts."""

from __future__ import annotations

import httpx
import pytest

from agent.v2.client import BlogV1Client
from agent.v2.state import Role
from agent.v2.tools import tools_for_role
from agent.v2.tools.admin import build_admin_tools
from agent.v2.tools.me import build_me_tools


def test_static_tool_counts_per_role() -> None:
    assert len(tools_for_role(Role.ZAKO)) == 0
    assert len(tools_for_role(Role.VISITOR)) == 4
    assert len(tools_for_role(Role.USER)) == 7
    assert len(tools_for_role(Role.ADMIN)) == 17
    assert len(tools_for_role(Role.SUPERADMIN)) == 17
    # Verify zero dynamic `load_*` fake tools exist in any role.
    for role in (Role.VISITOR, Role.USER, Role.ADMIN):
        names = [t.name for t in tools_for_role(role)]
        assert not any(n.startswith("load_") for n in names)


@pytest.mark.anyio
async def test_me_tools_forward_auth_and_idempotency_key() -> None:
    seen_headers: list[tuple[str, str, str | None, str | None]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen_headers.append(
            (
                req.method,
                req.url.path,
                req.headers.get("authorization"),
                req.headers.get("idempotency-key"),
            )
        )
        if req.url.path == "/api/v1/me/inbox":
            return httpx.Response(
                200,
                json={
                    "data": {
                        "unread_notifications": 2,
                        "unread_messages": 1,
                        "notifications": [
                            {"id": 5, "title": "系统", "content": "欢迎", "is_read": False}
                        ],
                    }
                },
            )
        if req.url.path == "/api/v1/me/favorites/42":
            return httpx.Response(200, json={"data": {"article_id": 42, "favorited": True}})
        return httpx.Response(200, json={"data": {"affected": 2}})

    client = BlogV1Client(base_url="http://blog.test", transport=httpx.MockTransport(handler))
    tools = {t.name: t for t in build_me_tools(client)}
    cfg = {"configurable": {"thread_id": "u3:c9", "delegation_token": "tok-abc"}}

    inbox = await tools["my_inbox"].ainvoke({"kind": "overview"}, config=cfg)
    assert "通知 **2** 条" in inbox

    fav = await tools["my_action"].ainvoke({"action": "favorite", "ids": [42]}, config=cfg)
    assert "已收藏文章 #42" in fav

    read_out = await tools["my_action"].ainvoke(
        {"action": "mark_notifications_read", "ids": []}, config=cfg
    )
    assert "2 条通知" in read_out

    assert seen_headers[0][2] == "Bearer tok-abc"
    assert seen_headers[1][3] and seen_headers[1][3].startswith("v2-u3:c9-favorite-")
    assert seen_headers[2][3] and seen_headers[2][3].startswith("v2-u3:c9-mark_notifications_read-")


@pytest.mark.anyio
async def test_admin_tools_cover_overview_list_and_idempotent_writes() -> None:
    calls: list[tuple[str, str, str | None]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        calls.append((req.method, req.url.path, req.headers.get("idempotency-key")))
        if req.url.path == "/api/v1/admin/overview":
            return httpx.Response(
                200,
                json={
                    "data": {
                        "days": 7,
                        "articles_total": 30,
                        "articles_public": 25,
                        "articles_draft": 5,
                        "recent_views": 980,
                        "pending_comments": 2,
                        "pending_guestbook": 1,
                        "accounts_total": 12,
                        "open_todos": 4,
                    }
                },
            )
        if req.url.path == "/api/v1/admin/todos" and req.method == "POST":
            return httpx.Response(201, json={"data": {"id": 88, "text": "写 v2 复盘"}})
        if req.url.path == "/api/v1/admin/articles/actions":
            return httpx.Response(200, json={"data": {"affected": 1}})
        if req.url.path == "/api/v1/admin/accounts/9/action":
            return httpx.Response(200, json={"data": {"user_id": 9, "action": "mute"}})
        if req.url.path == "/api/v1/admin/accounts":
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "id": 1,
                            "username": "alice",
                            "nickname": "Alice",
                            "role": "user",
                            "status": 0,
                        },
                        {
                            "id": 2,
                            "username": "bob",
                            "nickname": "Bob",
                            "role": "user",
                            "status": 1,
                        },
                    ]
                },
            )
        if req.url.path == "/api/v1/admin/diagnostics":
            return httpx.Response(
                200,
                json={
                    "data": {
                        "observedAt": "2026-12-13T00:20:00Z",
                        "host": {
                            "cpuCount": 2,
                            "cpuPercent": 12.5,
                            "load": [0.2, 0.15, 0.1],
                            "uptimeSeconds": 86400,
                            "memory": {
                                "totalBytes": 4 * 1024**3,
                                "availableBytes": 2 * 1024**3,
                                "swapTotalBytes": 0,
                                "swapUsedBytes": 0,
                            },
                            "disks": [
                                {
                                    "mount": "/",
                                    "totalBytes": 50 * 1024**3,
                                    "availableBytes": 30 * 1024**3,
                                }
                            ],
                        },
                        "services": [
                            {"name": "blog", "state": "running"},
                            {"name": "database", "state": "ready"},
                        ],
                    }
                },
            )
        if req.url.path == "/api/v1/admin/reports":
            return httpx.Response(
                200,
                json={
                    "data": {
                        "generatedAt": "2026-12-13 00:20",
                        "totalUsers": 20,
                        "activeUsers7d": 5,
                        "activeUsers30d": 11,
                        "totalConversations": 40,
                        "totalMessages": 200,
                        "totalComments": 9,
                        "roleCounts": [{"role": "user", "count": 19}],
                        "users": [{"id": 3, "name": "alice", "role": "user", "messages": 12}],
                        "totals": {"views": 1200, "likes": 30, "favorites": 10, "comments": 9},
                        "topViews": [{"id": 7, "title": "Rust 笔记", "views": 600}],
                        "daily": [{"date": "2026-12-12", "views": 88}],
                        "periods": [{"key": "2026-W50", "label": "2026 年第 50 周", "views": 300}],
                    }
                },
            )
        return httpx.Response(200, json={"data": []})

    client = BlogV1Client(base_url="http://blog.test", transport=httpx.MockTransport(handler))
    tools = {t.name: t for t in build_admin_tools(client)}
    cfg = {"configurable": {"thread_id": "u1:c1", "delegation_token": "admin-tok"}}

    overview = await tools["admin_overview"].ainvoke({"days": 7}, config=cfg)
    assert "近 7 天阅读量：980" in overview

    accounts = await tools["admin_list"].ainvoke({"resource": "accounts"}, config=cfg)
    assert "alice（Alice） | 角色: user | 状态: 正常" in accounts
    assert "bob（Bob） | 角色: user | 状态: 冻结" in accounts

    diag = await tools["admin_diagnostics"].ainvoke({}, config=cfg)
    assert "CPU：2 核" in diag and "database: **ready**" in diag

    rep_users = await tools["admin_report"].ainvoke({"kind": "users"}, config=cfg)
    assert "注册用户总数：20" in rep_users and "alice" in rep_users

    rep_notes = await tools["admin_report"].ainvoke({"kind": "notes"}, config=cfg)
    assert "Rust 笔记" in rep_notes

    rep_daily = await tools["admin_report"].ainvoke({"kind": "daily"}, config=cfg)
    assert "2026-12-12: 88 次" in rep_daily

    rep_week = await tools["admin_report"].ainvoke({"kind": "week", "limit": 4}, config=cfg)
    assert "2026 年第 50 周" in rep_week

    todo = await tools["admin_manage_todo"].ainvoke(
        {"action": "create", "text": "写 v2 复盘", "due_date": "2026-12-20"}, config=cfg
    )
    assert "#88" in todo

    pin = await tools["admin_manage_article"].ainvoke(
        {"action": "pin", "article_ids": [42]}, config=cfg
    )
    assert "影响 1 篇文章" in pin

    mute = await tools["admin_manage_account"].ainvoke(
        {"user_id": 9, "action": "mute", "duration_hours": 24}, config=cfg
    )
    assert "用户 #9" in mute

    # Every write endpoint carried an Idempotency-Key header.
    assert all(idem is not None for method, _, idem in calls if method != "GET")
