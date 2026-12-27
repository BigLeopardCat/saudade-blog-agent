"""Contract tests for v2 personal (3) & admin (8) tools and static role-scoped counts."""

from __future__ import annotations

import httpx
import pytest

from agent.v2.client import BlogV1Client
from agent.v2.policy import build_proposal, classify_risk
from agent.v2.state import RiskTier, Role
from agent.v2.tools import tools_for_role
from agent.v2.tools.admin import build_admin_tools
from agent.v2.tools.me import build_me_tools


def test_static_tool_counts_per_role() -> None:
    assert len(tools_for_role(Role.ZAKO)) == 0
    assert len(tools_for_role(Role.VISITOR)) == 4
    assert len(tools_for_role(Role.USER)) == 11
    assert len(tools_for_role(Role.ADMIN)) == 29
    assert len(tools_for_role(Role.SUPERADMIN)) == 29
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

    mute = await tools["admin_sanction_account"].ainvoke(
        {"user_id": 9, "action": "mute", "duration_hours": 24}, config=cfg
    )
    assert "用户 #9" in mute

    # Every write endpoint carried an Idempotency-Key header.
    assert all(idem is not None for method, _, idem in calls if method != "GET")


@pytest.mark.anyio
async def test_admin_edit_article_and_draft_read_and_hitl_policy() -> None:
    seen: list[tuple[str, str, str | None]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append((req.method, req.url.path, req.headers.get("Idempotency-Key")))
        if req.method == "POST" and req.url.path == "/api/v1/admin/articles":
            return httpx.Response(
                201,
                json={
                    "data": {
                        "id": 91,
                        "title": "新草稿标题",
                        "status": "draft",
                        "is_public": False,
                        "description": "摘要",
                        "editor_url": "/dashboard/notes/newnote/91",
                        "content_chars": 42,
                        "updated_at": "2026-12-13T17:20:00",
                    }
                },
            )
        if req.method == "GET" and req.url.path == "/api/v1/admin/articles/91":
            return httpx.Response(
                200,
                json={
                    "data": {
                        "id": 91,
                        "title": "新草稿标题",
                        "url": "/article/91",
                        "status": "draft",
                        "is_public": False,
                        "editor_url": "/dashboard/notes/newnote/91",
                        "content": "# 第一章\n\n草稿正文内容",
                        "headings": [{"level": 1, "title": "第一章"}],
                        "stats": {"views": 0, "likes": 0, "comments": 0},
                    }
                },
            )
        if req.method == "PATCH" and req.url.path == "/api/v1/admin/articles/91":
            return httpx.Response(
                200,
                json={
                    "data": {
                        "id": 91,
                        "title": "润色后的标题",
                        "status": "draft",
                        "is_public": False,
                        "description": "润色摘要",
                        "editor_url": "/dashboard/notes/newnote/91",
                        "content_chars": 50,
                        "updated_at": "2026-12-13T17:25:00",
                    }
                },
            )
        return httpx.Response(404, json={"error": {"code": "not_found", "message": "not found"}})

    client = BlogV1Client(base_url="http://blog.test", transport=httpx.MockTransport(handler))
    admin_tools = {t.name: t for t in tools_for_role(Role.ADMIN, client=client)}
    cfg = {"configurable": {"thread_id": "u1:c9", "delegation_token": "admin-tok"}}

    created = await admin_tools["admin_edit_article"].ainvoke(
        {
            "action": "create_draft",
            "title": "新草稿标题",
            "description": "摘要",
            "content": "# 第一章\n\n草稿正文内容",
        },
        config=cfg,
    )
    assert "#91" in created and "/dashboard/notes/newnote/91" in created and "未公开发布" in created

    draft_read = await admin_tools["read_article"].ainvoke({"article_id": 91}, config=cfg)
    assert "[状态: draft]" in draft_read and "草稿正文内容" in draft_read

    updated = await admin_tools["admin_edit_article"].ainvoke(
        {
            "action": "update_article",
            "article_id": 91,
            "title": "润色后的标题",
            "description": "润色摘要",
        },
        config=cfg,
    )
    assert "已更新文章 #91" in updated and "润色后的标题" in updated
    assert all(idem is not None for m, _, idem in seen if m in {"POST", "PATCH"})
    await client.aclose()

    # Policy: admin_edit_article executes directly (Tier 1) with Idempotency-Key.
    assert (
        classify_risk("admin_edit_article", {"action": "create_draft"})
        is RiskTier.TIER_1_LOW_WRITE
    )
    assert (
        classify_risk("admin_edit_article", {"action": "update_article", "article_id": 91})
        is RiskTier.TIER_1_LOW_WRITE
    )
    proposal = build_proposal(
        [
            {
                "id": "call_edit_1",
                "name": "admin_edit_article",
                "args": {
                    "action": "create_draft",
                    "title": "新草稿标题",
                    "description": "摘要",
                    "content": "# 第一章\n\n正文预览",
                },
            }
        ]
    ).to_dict()
    assert proposal["title"] == "请确认：新建文章草稿"
    assert "非公开草稿" in str(proposal["items"][0]["fields"])


@pytest.mark.anyio
async def test_admin_gallery_tools_and_hitl_policy() -> None:
    seen: list[tuple[str, str, str | None]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append((req.method, req.url.path, req.headers.get("Idempotency-Key")))
        if req.method == "GET" and req.url.path == "/api/v1/admin/gallery":
            assert req.url.params.get("folder_id") == "2"
            return httpx.Response(
                200,
                json={
                    "data": {
                        "summary": {
                            "total_images": 12,
                            "local_images": 4,
                            "r2_images": 8,
                            "favorite_images": 2,
                            "uncategorized_images": 3,
                            "folder_count": 2,
                        },
                        "folders": [
                            {"id": 1, "parent_id": 0, "name": "文章封面", "image_count": 5},
                            {"id": 2, "parent_id": 0, "name": "摄影记录", "image_count": 4},
                        ],
                        "images": [
                            {
                                "id": 15,
                                "url": "https://img.example/sunset.webp",
                                "storage": "r2",
                                "display_name": "海边日落",
                                "description": "胶片风格",
                                "folder_id": 2,
                                "folder_name": "摄影记录",
                                "is_favorite": True,
                            }
                        ],
                        "next_cursor": None,
                    }
                },
            )
        if req.method == "POST" and req.url.path == "/api/v1/admin/gallery/actions":
            body = req.read().decode("utf-8")
            if '"create_folder"' in body:
                return httpx.Response(
                    201,
                    json={
                        "data": {
                            "action": "create_folder",
                            "changed": True,
                            "affected": 1,
                            "folder": {
                                "id": 7,
                                "parent_id": 0,
                                "name": "旅行相册",
                                "image_count": 0,
                            },
                        }
                    },
                )
            if '"set_article_cover"' in body:
                return httpx.Response(
                    200,
                    json={
                        "data": {
                            "action": "set_article_cover",
                            "changed": True,
                            "affected": 1,
                            "article_id": 42,
                            "cover_url": "https://img.example/sunset.webp",
                        }
                    },
                )
            if '"delete_images"' in body:
                return httpx.Response(
                    200,
                    json={
                        "data": {
                            "action": "delete_images",
                            "changed": True,
                            "affected": 1,
                            "changed_ids": [15],
                            "cleanup_pending_ids": [15],
                        }
                    },
                )
            return httpx.Response(
                200,
                json={
                    "data": {
                        "action": "move",
                        "changed": True,
                        "affected": 1,
                        "changed_ids": [15],
                    }
                },
            )
        return httpx.Response(404, json={"error": {"code": "not_found", "message": "not found"}})

    client = BlogV1Client(base_url="http://blog.test", transport=httpx.MockTransport(handler))
    admin_tools = {t.name: t for t in tools_for_role(Role.ADMIN, client=client)}
    cfg = {"configurable": {"thread_id": "u1:c11", "delegation_token": "admin-tok"}}

    listed = await admin_tools["admin_list"].ainvoke(
        {"resource": "gallery", "status": "folder:2", "limit": 10}, config=cfg
    )
    assert "共 **12** 张图片" in listed and "摄影记录" in listed and "海边日落 ⭐" in listed

    created = await admin_tools["admin_manage_gallery"].ainvoke(
        {"action": "create_folder", "name": "旅行相册"}, config=cfg
    )
    assert "#7「旅行相册」" in created

    cover = await admin_tools["admin_manage_gallery"].ainvoke(
        {"action": "set_article_cover", "article_id": 42, "image_id": 15, "fit": "cover"},
        config=cfg,
    )
    assert "文章 #42" in cover and "图片 #15" in cover

    deleted = await admin_tools["admin_delete_records"].ainvoke(
        {"resource": "gallery_image", "ids": [15]}, config=cfg
    )
    assert "清理队列" in deleted
    assert all(idem is not None for m, _, idem in seen if m == "POST")
    await client.aclose()

    # Policy: non-destructive gallery ops stay Tier 1; deletions use Tier 2 admin_delete_records.
    assert (
        classify_risk("admin_manage_gallery", {"action": "create_folder", "name": "旅行"})
        is RiskTier.TIER_1_LOW_WRITE
    )
    assert (
        classify_risk("admin_manage_gallery", {"action": "move", "image_ids": [15], "folder_id": 2})
        is RiskTier.TIER_1_LOW_WRITE
    )
    assert (
        classify_risk(
            "admin_manage_gallery", {"action": "move", "image_ids": [15, 16], "folder_id": 2}
        )
        is RiskTier.TIER_1_LOW_WRITE
    )
    assert (
        classify_risk("admin_delete_records", {"resource": "gallery_image", "ids": [15]})
        is RiskTier.TIER_2_HIGH_WRITE
    )
    assert (
        classify_risk("admin_delete_records", {"resource": "gallery_folder", "ids": [7]})
        is RiskTier.TIER_2_HIGH_WRITE
    )
    proposal = build_proposal(
        [
            {
                "id": "call_gal_del",
                "name": "admin_manage_gallery",
                "args": {"action": "delete_images", "image_ids": [15, 16]},
            }
        ]
    ).to_dict()
    assert proposal["title"] == "请确认：删除图库图片"
    assert "#15、#16（共 2 张）" in str(proposal["items"][0]["fields"])
    assert "自动拦截" in str(proposal["items"][0]["fields"])


@pytest.mark.anyio
async def test_quota_and_support_tools_end_to_end() -> None:
    seen: list[tuple[str, str]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append((req.method, req.url.path))
        if req.url.path == "/api/v1/public/support/topics":
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "id": "quota-reset",
                            "question": "对话额度用完了怎么申请重置？",
                            "answer": "在对话框直接找泠月喵申请。",
                            "href": "/support",
                        }
                    ]
                },
            )
        if req.url.path == "/api/v1/me/quota":
            return httpx.Response(
                200,
                json={
                    "data": {
                        "used": 18,
                        "limit": 20,
                        "remaining": 2,
                        "unlimited": False,
                        "pending_request": None,
                    }
                },
            )
        if req.url.path == "/api/v1/me/quota/apply":
            return httpx.Response(201, json={"data": {"id": 31, "reason": "学习需要"}})
        if req.url.path == "/api/v1/admin/quota-requests":
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "id": 31,
                            "user_id": 7,
                            "username": "alice",
                            "nickname": "Alice",
                            "used": 18,
                            "limit": 20,
                            "reason": "学习需要",
                            "status": 0,
                        }
                    ]
                },
            )
        if req.url.path == "/api/v1/admin/quota-requests/31/review":
            return httpx.Response(
                200,
                json={
                    "data": {
                        "request_id": 31,
                        "user_id": 7,
                        "name": "Alice",
                        "approved": True,
                        "used": 0,
                        "limit": 20,
                    }
                },
            )
        if req.url.path == "/api/v1/admin/accounts/7/action":
            return httpx.Response(200, json={"data": {"user_id": 7, "action": "reset_quota"}})
        if req.url.path == "/api/v1/me/support/cases" and req.method == "POST":
            return httpx.Response(
                201,
                json={
                    "data": {
                        "id": 12,
                        "kind": "question",
                        "subject": "额度答疑",
                        "status": "resolved",
                        "rating": 5,
                        "ratingComment": "太棒了",
                    }
                },
            )
        if req.url.path == "/api/v1/admin/support/cases":
            return httpx.Response(
                200,
                json={
                    "data": {
                        "items": [
                            {
                                "id": 12,
                                "ownerId": 7,
                                "kind": "ticket",
                                "subject": "额度答疑",
                                "status": "waiting_staff",
                                "rating": 5,
                            }
                        ]
                    }
                },
            )
        if req.url.path == "/api/v1/admin/support/cases/12/action":
            return httpx.Response(
                200, json={"data": {"id": 12, "status": "waiting_user", "kind": "ticket"}}
            )
        return httpx.Response(404, json={"error": {"code": "not_found", "message": "not found"}})

    client = BlogV1Client(base_url="http://blog.test", transport=httpx.MockTransport(handler))
    admin_tools = {t.name: t for t in tools_for_role(Role.ADMIN, client=client)}
    cfg = {"configurable": {"thread_id": "u1:c15", "delegation_token": "tok"}}

    faq = await admin_tools["browse_site"].ainvoke({"resource": "faq"}, config=cfg)
    assert "对话额度用完了怎么申请重置" in faq and "/support" in faq

    nav_msg = await admin_tools["page_action"].ainvoke(
        {"action": "navigate", "target": "常见问题"}, config=cfg
    )
    assert "/support" in nav_msg

    quota_txt = await admin_tools["my_activity"].ainvoke({"kind": "quota"}, config=cfg)
    assert "剩余 **2** 轮" in quota_txt

    apply_txt = await admin_tools["my_action"].ainvoke(
        {"action": "apply_quota", "reason": "学习需要"}, config=cfg
    )
    assert "#31" in apply_txt

    qlist = await admin_tools["admin_list"].ainvoke({"resource": "quota_requests"}, config=cfg)
    assert "申请 #31" in qlist and "18/20" in qlist

    qrev = await admin_tools["admin_moderate"].ainvoke(
        {"resource": "quota_request", "action": "approve", "ids": [31]}, config=cfg
    )
    assert "已批准并重置额度" in qrev

    qrst = await admin_tools["admin_manage_account"].ainvoke(
        {"user_id": 7, "action": "reset_quota"}, config=cfg
    )
    assert "已重置用户 #7 的对话额度" in qrst

    fb_msg = await admin_tools["my_support"].ainvoke(
        {"action": "prompt_feedback", "subject": "额度答疑"}, config=cfg
    )
    assert "五星评分" in fb_msg

    rated = await admin_tools["my_support"].ainvoke(
        {
            "action": "resolve_and_rate",
            "subject": "额度答疑",
            "rating": 5,
            "rating_comment": "太棒了",
        },
        config=cfg,
    )
    assert "★★★★★" in rated and "太棒了" in rated

    scases = await admin_tools["admin_list"].ainvoke({"resource": "support_cases"}, config=cfg)
    assert "工单 #12" in scases and "5★" in scases

    srep = await admin_tools["admin_moderate"].ainvoke(
        {"resource": "support_case", "action": "reply", "ids": [12], "reply_text": "已处理"},
        config=cfg,
    )
    assert "工单 #12" in srep
    await client.aclose()


@pytest.mark.anyio
async def test_inbox_pagination_detail_batch_state_and_protected_delete() -> None:
    import json

    recorded: list[tuple[str, str, dict[str, object]]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        body: dict[str, object] = {}
        if req.content:
            body = json.loads(req.content.decode("utf-8"))
        recorded.append((req.method, str(req.url), body))
        if req.url.path == "/api/v1/me/inbox":
            return httpx.Response(
                200,
                json={
                    "data": {
                        "unread_notifications": 35,
                        "unread_messages": 2,
                        "page": 2,
                        "limit": 15,
                        "notifications_total": 35,
                        "notifications_has_more": True,
                        "notifications": [
                            {
                                "id": 18,
                                "kind": "notice",
                                "title": "磁盘告警",
                                "content": "磁盘 88%",
                                "is_read": False,
                                "is_important": True,
                            }
                        ],
                    }
                },
            )
        if req.url.path == "/api/v1/me/notifications/18":
            return httpx.Response(
                200,
                json={
                    "data": {
                        "id": 18,
                        "kind": "notice",
                        "title": "磁盘告警",
                        "content": "完整告警正文" * 40,
                        "is_read": False,
                        "is_important": True,
                        "created_at": "2026-12-27T08:23:00",
                    }
                },
            )
        if req.url.path == "/api/v1/me/notifications/state":
            return httpx.Response(200, json={"data": {"affected": 2, "unread_count": 37}})
        if req.url.path == "/api/v1/me/messages":
            return httpx.Response(
                200, json={"data": {"affected": 1, "skipped_important": 1, "unread": {}}}
            )
        return httpx.Response(200, json={"data": {"affected": 1}})

    client = BlogV1Client(base_url="http://blog.test", transport=httpx.MockTransport(handler))
    tools = {t.name: t for t in build_me_tools(client)}
    cfg = {"configurable": {"thread_id": "u3:c12", "delegation_token": "tok-xyz"}}

    page2 = await tools["my_inbox"].ainvoke(
        {"kind": "notifications", "page": 2, "important_only": True}, config=cfg
    )
    assert "第 2/3 页" in page2 and "传 page=3" in page2 and "★" in page2

    detail = await tools["my_inbox"].ainvoke(
        {"kind": "notifications", "detail_id": 18}, config=cfg
    )
    assert "完整告警正文" in detail and "★重要" in detail

    unread_res = await tools["my_action"].ainvoke(
        {"action": "mark_notifications_unread", "ids": [18, 19]}, config=cfg
    )
    assert "2 条通知标为未读" in unread_res and "剩余未读 37 条" in unread_res

    del_msg = await tools["my_delete_messages"].ainvoke(
        {"ids": [10, 11], "folder": "inbox"}, config=cfg
    )
    assert "删除 1 条站内信副本" in del_msg and "自动跳过 1 条标为重要的信件" in del_msg
    assert recorded[-1][2]["skip_important"] is True
    assert classify_risk("my_delete_messages", {"ids": [10]}) is RiskTier.TIER_2_HIGH_WRITE
    await client.aclose()


@pytest.mark.anyio
async def test_batch_todos_and_domain_blast_radius_caps() -> None:
    patched: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        patched.append(req.url.path)
        return httpx.Response(200, json={"data": {"ok": True}})

    client = BlogV1Client(base_url="http://blog.test", transport=httpx.MockTransport(handler))
    tools = {t.name: t for t in build_admin_tools(client)}
    cfg = {"configurable": {"thread_id": "u1:c1", "delegation_token": "tok-admin"}}

    todo_res = await tools["admin_manage_todo"].ainvoke(
        {"action": "complete", "ids": [3, 5, 8]}, config=cfg
    )
    assert "3/3 条待办" in todo_res
    assert patched == ["/api/v1/admin/todos/3", "/api/v1/admin/todos/5", "/api/v1/admin/todos/8"]

    # High-blast delete (article > 20) is blocked cleanly before hitting backend.
    cap_msg = await tools["admin_delete_records"].ainvoke(
        {"resource": "article", "ids": list(range(1, 25))}, config=cfg
    )
    assert "单次最多支持 20 条" in cap_msg
    assert len(patched) == 3

    # Support case moderation > 10 is capped for manual review safety.
    sup_cap = await tools["admin_moderate"].ainvoke(
        {"resource": "support_case", "action": "resolve", "ids": list(range(1, 13))},
        config=cfg,
    )
    assert "最多支持 10 条" in sup_cap
    await client.aclose()
