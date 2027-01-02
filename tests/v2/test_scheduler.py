"""Tests for DBOS scheduler service, delegation store, worker delivery, and `/automations`."""

from __future__ import annotations

import stat
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import jwt
import pytest
from fastapi.testclient import TestClient

from agent.main import create_app
from agent.scheduling.delegation_store import (
    load_background_delegation,
    save_background_delegation,
)
from agent.scheduling.service import (
    DbosSchedulerService,
    normalize_dbos_dsn,
    validate_cron,
)
from agent.scheduling.worker import (
    build_run_id,
    collect_scheduled_payload,
    deliver_scheduled_result,
)
from agent.v2.client import BlogV1Client
from agent.v2.extensions.registry import ExtensionRegistry
from agent.v2.extensions.scheduler import SchedulerExtension
from agent.v2.policy import build_proposal, classify_risk
from agent.v2.router import V2Runtime
from agent.v2.state import RiskTier, Role
from config.settings import settings


class FakeDbosBackend:
    """In-memory stand-in matching ``DBOSClient`` schedule control-plane methods."""

    def __init__(self) -> None:
        self.schedules: dict[str, dict[str, Any]] = {}
        self.triggered: list[str] = []
        self.destroyed = False

    def list_schedules(
        self,
        *,
        status: Any = None,
        workflow_name: Any = None,
        schedule_name_prefix: Any = None,
        application_name: Any = None,
    ) -> list[dict[str, Any]]:
        _ = (status, schedule_name_prefix)
        out: list[dict[str, Any]] = []
        for row in self.schedules.values():
            if workflow_name and row["workflow_name"] != workflow_name:
                continue
            if application_name and row["application_name"] != application_name:
                continue
            out.append(dict(row))
        return out

    def get_schedule(self, name: str) -> dict[str, Any] | None:
        row = self.schedules.get(name)
        return dict(row) if row is not None else None

    def create_schedule(
        self,
        *,
        schedule_name: str,
        workflow_name: str,
        schedule: str,
        context: Any = None,
        automatic_backfill: bool = False,
        cron_timezone: str | None = None,
        application_name: str | None = None,
    ) -> None:
        self.schedules[schedule_name] = {
            "schedule_id": f"id-{schedule_name}",
            "schedule_name": schedule_name,
            "workflow_name": workflow_name,
            "schedule": schedule,
            "status": "ACTIVE",
            "context": context,
            "last_fired_at": None,
            "automatic_backfill": automatic_backfill,
            "cron_timezone": cron_timezone,
            "application_name": application_name,
        }

    def pause_schedule(self, name: str) -> None:
        self.schedules[name]["status"] = "PAUSED"

    def resume_schedule(self, name: str) -> None:
        self.schedules[name]["status"] = "ACTIVE"

    def delete_schedule(self, name: str) -> None:
        self.schedules.pop(name, None)

    def trigger_schedule(self, schedule_name: str) -> Any:
        self.triggered.append(schedule_name)

        class _Handle:
            workflow_id = f"wf-trigger-{schedule_name}"

        return _Handle()

    def destroy(self) -> None:
        self.destroyed = True


def test_dsn_normalization_and_cron_guardrails() -> None:
    assert normalize_dbos_dsn("postgres://u:p@127.0.0.1/db") == (
        "postgresql+psycopg://u:p@127.0.0.1/db"
    )
    assert normalize_dbos_dsn("postgresql://u:p@127.0.0.1/db") == (
        "postgresql+psycopg://u:p@127.0.0.1/db"
    )
    assert normalize_dbos_dsn("postgresql+psycopg://u:p@127.0.0.1/db") == (
        "postgresql+psycopg://u:p@127.0.0.1/db"
    )

    ok, normalized = validate_cron("0 9 * * *")
    assert ok and normalized == "0 9 * * *"

    ok_5m, _ = validate_cron("*/5 * * * *")
    assert ok_5m

    bad_1m, msg_1m = validate_cron("* * * * *")
    assert not bad_1m and "5 分钟" in msg_1m

    bad_6f, msg_6f = validate_cron("0 0 9 * * *")
    assert not bad_6f and "5 段" in msg_6f

    bad_syntax, _ = validate_cron("99 99 * * *")
    assert not bad_syntax


def test_delegation_store_saves_mode_0600_and_rejects_malformed(tmp_path: Path) -> None:
    fake_jwt = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOjF9.signature123"
    assert not save_background_delegation(0, fake_jwt, base_dir=tmp_path)
    assert not save_background_delegation(1, "not-a-jwt", base_dir=tmp_path)
    assert save_background_delegation(1, fake_jwt, base_dir=tmp_path)
    assert load_background_delegation(1, base_dir=tmp_path) == fake_jwt
    mode = stat.S_IMODE((tmp_path / "owner_1.token").stat().st_mode)
    assert mode == 0o600


@pytest.mark.anyio
async def test_scheduler_service_owner_isolation_and_tool_dispatch() -> None:
    backend = FakeDbosBackend()
    service = DbosSchedulerService(backend)
    ext = SchedulerExtension(enabled=True, service=service)
    client = BlogV1Client(base_url="http://blog.test")
    tools = {t.name: t for t in ext.build_tools(Role.ADMIN, client)}
    cfg_owner1 = {"configurable": {"uid": 1, "thread_id": "u1:c1"}}
    cfg_owner2 = {"configurable": {"uid": 2, "thread_id": "u2:c1"}}

    created_msg = await tools["manage_schedule"].ainvoke(
        {
            "action": "create",
            "name": "每日站点巡检",
            "cron": "0 9 * * *",
            "kind": "site_digest",
            "task_prompt": "检查待审核评论和磁盘空间",
        },
        config=cfg_owner1,
    )
    assert "已创建定时任务" in created_msg
    recs = await service.list_for_owner(1)
    assert len(recs) == 1
    sid = recs[0].schedule_id
    assert sid.startswith("sc_") and len(sid) == 35

    # Owner 2 cannot see or mutate owner 1's schedule.
    assert await service.list_for_owner(2) == []
    denied = await tools["cancel_schedule"].ainvoke({"schedule_id": sid}, config=cfg_owner2)
    assert "未找到" in denied

    listed = await tools["manage_schedule"].ainvoke({"action": "list"}, config=cfg_owner1)
    assert "每日站点巡检" in listed and "站点巡检简报" in listed

    paused = await tools["manage_schedule"].ainvoke(
        {"action": "pause", "schedule_id": sid}, config=cfg_owner1
    )
    assert "已暂停" in paused

    resumed = await tools["manage_schedule"].ainvoke(
        {"action": "resume", "schedule_id": sid}, config=cfg_owner1
    )
    assert "已恢复" in resumed

    triggered = await tools["manage_schedule"].ainvoke(
        {"action": "trigger", "schedule_id": sid}, config=cfg_owner1
    )
    assert "立即触发" in triggered and backend.triggered == [sid]

    cancelled = await tools["cancel_schedule"].ainvoke({"schedule_id": sid}, config=cfg_owner1)
    assert "已取消" in cancelled
    assert await service.list_for_owner(1) == []

    # Policy check: list is Tier 0, create/pause/resume/trigger execute directly (Tier 1),
    # and permanent cancel (`cancel_schedule`) requires Tier 2 HITL.
    assert classify_risk("manage_schedule", {"action": "list"}) is RiskTier.TIER_0_READ
    for act in ("create", "pause", "resume", "trigger"):
        assert classify_risk("manage_schedule", {"action": act}) is RiskTier.TIER_1_LOW_WRITE
    assert classify_risk("cancel_schedule", {"schedule_id": sid}) is RiskTier.TIER_2_HIGH_WRITE

    proposal = build_proposal(
        [
            {
                "id": "call_sched_1",
                "name": "manage_schedule",
                "args": {
                    "action": "create",
                    "name": "每日站点巡检",
                    "cron": "0 9 * * *",
                    "task_prompt": "检查待审评论",
                },
            }
        ]
    ).to_dict()
    assert proposal["title"] == "请确认：新建定时任务"
    assert "0 9 * * *" in str(proposal["items"][0]["fields"])
    await service.aclose()
    assert backend.destroyed


def test_worker_collect_and_idempotent_delivery() -> None:
    seen_posts: list[dict[str, Any]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/api/v1/admin/overview":
            return httpx.Response(
                200,
                json={
                    "data": {
                        "days": 7,
                        "articles_total": 18,
                        "articles_public": 15,
                        "articles_draft": 3,
                        "recent_views": 420,
                        "pending_comments": 1,
                        "pending_guestbook": 0,
                        "open_todos": 2,
                    }
                },
            )
        if req.url.path == "/api/v1/admin/diagnostics":
            return httpx.Response(
                200,
                json={
                    "data": {
                        "host": {
                            "cpuPercent": 14.2,
                            "memory": {"totalBytes": 4000, "availableBytes": 2000},
                        },
                        "services": [{"name": "blog", "state": "running"}],
                    }
                },
            )
        if req.url.path == "/api/v1/admin/todos":
            return httpx.Response(200, json={"data": [{"id": 3, "text": "写周报"}]})
        if req.url.path == "/api/v1/admin/automation-results":
            import json as _json

            seen_posts.append(_json.loads(req.content.decode("utf-8")))
            return httpx.Response(
                200,
                json={"data": {"notificationId": 77, "replayed": False}},
            )
        return httpx.Response(404)

    http_client = httpx.Client(transport=httpx.MockTransport(handler))
    ts = datetime(2026, 12, 13, 1, 0, tzinfo=UTC)
    rendered = collect_scheduled_payload(
        ts,
        {
            "owner_id": 1,
            "name": "早间巡检",
            "kind": "site_digest",
            "task_prompt": "检查评论与磁盘",
        },
        http_client=http_client,
        token_override="a.b.c",
    )
    assert rendered["title"] == "定时简报：早间巡检"
    assert "文章共 18 篇" in rendered["content"]
    assert "CPU 14.2%" in rendered["content"]
    assert "#3 写周报" in rendered["content"]

    run_id = build_run_id("sched-sc_0000-trigger-2026-12-13T01:00:00+00:00")
    assert run_id.startswith("dbos_") and run_id.replace("_", "").isalnum()

    receipt = deliver_scheduled_result(
        owner_id=1,
        schedule_id="sc_" + "a" * 32,
        run_id=run_id,
        title=rendered["title"],
        content=rendered["content"],
        result_text=rendered["result_text"],
        http_client=http_client,
        token_override="a.b.c",
    )
    assert receipt["data"]["notificationId"] == 77
    assert seen_posts[0]["runId"] == run_id
    assert seen_posts[0]["scheduleId"] == "sc_" + "a" * 32
    http_client.close()


def test_automations_routes_and_background_delegation_capture(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    secret = "test-assertion-secret-32-chars-minimum!!"
    monkeypatch.setattr(settings, "agent_assertion_secret", secret)
    monkeypatch.setattr(settings, "delegation_dir", str(tmp_path))

    backend = FakeDbosBackend()
    service = DbosSchedulerService(backend)
    app = create_app()
    app.state.v2_runtime = V2Runtime(
        extensions=ExtensionRegistry([SchedulerExtension(enabled=True, service=service)]),
        scheduler=service,
    )

    bg_tok = "eyJhbGciOiJIUzI1NiJ9.eyJzY29wZSI6ImJhY2tncm91bmQifQ.sig456"
    admin_assertion = jwt.encode(
        {
            "sub": 1,
            "aud": "agent",
            "exp": int(time.time()) + 120,
            "role": "admin",
            "delegation": "d.e.f",
            "background_delegation": bg_tok,
        },
        secret,
        algorithm="HS256",
    )
    user_assertion = jwt.encode(
        {"sub": 2, "aud": "agent", "exp": int(time.time()) + 120, "role": "user"},
        secret,
        algorithm="HS256",
    )

    client = TestClient(app)
    r_denied = client.get("/automations", headers={"X-Agent-Assertion": user_assertion})
    assert r_denied.status_code == 403

    r_list = client.get("/automations", headers={"X-Agent-Assertion": admin_assertion})
    assert r_list.status_code == 200
    assert r_list.json() == {"items": []}
    # Admin request automatically persisted background_delegation into owner_1.token.
    assert load_background_delegation(1, base_dir=tmp_path) == bg_tok

    # Populate a schedule and cancel it via /automations/control with version check.
    sid = "sc_" + "b" * 32
    backend.create_schedule(
        schedule_name=sid,
        workflow_name="saudade_scheduled_job",
        schedule="0 9 * * *",
        context={
            "owner_id": 1,
            "schedule_id": sid,
            "name": "测试提醒",
            "kind": "reminder",
            "task_prompt": "喝水",
        },
        cron_timezone="Asia/Shanghai",
        application_name="saudade-agent-scheduler",
    )
    items = client.get("/automations", headers={"X-Agent-Assertion": admin_assertion}).json()[
        "items"
    ]
    assert len(items) == 1 and items[0]["schedule_id"] == sid
    assert items[0]["id"] == sid
    assert items[0]["title"] == "测试提醒"
    assert items[0]["status"] == "active"
    assert items[0]["next_run_at"]
    version = items[0]["version"]

    bad_ver = client.post(
        "/automations/control",
        headers={"X-Agent-Assertion": admin_assertion},
        json={"schedule_id": sid, "action": "cancel", "version": "0" * 64},
    )
    assert bad_ver.status_code == 409

    ok_cancel = client.post(
        "/automations/control",
        headers={"X-Agent-Assertion": admin_assertion},
        json={"schedule_id": sid, "action": "cancel", "version": version},
    )
    assert ok_cancel.status_code == 200 and ok_cancel.json()["ok"] is True
    assert backend.schedules == {}


@pytest.mark.anyio
async def test_schedule_action_one_shot_and_worker_execution() -> None:
    from agent.scheduling.service import validate_run_at
    from agent.scheduling.worker import execute_scheduled_action

    ref = datetime(2027, 1, 1, 12, 0, tzinfo=UTC)
    ok_past, err_past, _ = validate_run_at("2027-01-01 12:00", now=ref)
    assert not ok_past and "晚于当前时间" in err_past
    ok_fut, iso_fut, cron_fut = validate_run_at("2027-01-02 09:30", now=ref)
    assert ok_fut and iso_fut.startswith("2027-01-02T09:30:00") and cron_fut == "30 9 2 1 *"

    backend = FakeDbosBackend()
    service = DbosSchedulerService(backend)
    ext = SchedulerExtension(enabled=True, service=service)
    tools = {t.name: t for t in ext.build_tools(Role.ADMIN, BlogV1Client(base_url="http://x"))}
    cfg = {"configurable": {"uid": 1}}

    res = await tools["schedule_action"].ainvoke(
        {
            "action_kind": "cleanup_notifications",
            "name": "每周清理已读通知",
            "cron": "0 3 * * 0",
            "older_than_days": 7,
        },
        config=cfg,
    )
    assert "已创建定时任务" in res and "每周清理已读通知" in res
    recs = await service.list_for_owner(1)
    assert len(recs) == 1 and recs[0].kind == "cleanup_notifications"
    panel = recs[0].to_panel_dict()
    assert panel["status"] == "active" and panel["id"] == recs[0].schedule_id
    assert "7 天前" in panel["instruction"]

    posted: list[tuple[str, str | None, dict[str, Any]]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        import json as _json

        body = _json.loads(req.content.decode("utf-8"))
        posted.append((req.url.path, req.headers.get("Idempotency-Key"), body))
        if req.url.path == "/api/v1/admin/automation-actions":
            return httpx.Response(
                200,
                json={
                    "data": {
                        "action": "cleanup_notifications",
                        "affected": 5,
                        "detail": "已清理 5 条站内通知。",
                    }
                },
            )
        if req.url.path == "/api/protected/automation-announcements":
            return httpx.Response(
                200,
                json={"data": {"announcementId": 88, "notificationCount": 12}},
            )
        return httpx.Response(404)

    with httpx.Client(transport=httpx.MockTransport(handler)) as http_client:
        out_clean = execute_scheduled_action(
            ref,
            "dbos_clean1",
            {
                "owner_id": 1,
                "name": "每周清理已读通知",
                "kind": "cleanup_notifications",
                "action_payload": {"older_than_days": 7, "include_unread": False},
            },
            http_client=http_client,
            token_override="tok",
        )
        assert "已清理 5 条站内通知" in out_clean["content"]
        assert posted[0][0] == "/api/v1/admin/automation-actions"
        assert posted[0][1] == "sched-dbos_clean1"

        out_ann = execute_scheduled_action(
            ref,
            "dbos_ann1",
            {
                "owner_id": 1,
                "name": "元旦公告",
                "kind": "publish_announcement",
                "action_payload": {"title": "新年快乐", "content": "祝大家元旦快乐！"},
            },
            http_client=http_client,
            token_override="tok",
        )
        assert "#88" in out_ann["content"] and "12 位用户" in out_ann["content"]
        assert posted[1][0] == "/api/protected/automation-announcements"


@pytest.mark.anyio
async def test_ops_memory_ttl_directive_and_visitor_injection() -> None:
    from agent.v2.middleware import _format_tail_context_sections
    from agent.v2.policy import ApprovalPolicy
    from agent.v2.state import CallerIdentity, RunContext
    from agent.v2.steward.models import MemoryItem
    from agent.v2.steward.store import InMemoryStewardStore
    from mcp_servers.blog.ops_tools import build_ops_memory_tool

    store = InMemoryStewardStore()
    mem_tool = build_ops_memory_tool(store)
    cfg = {"configurable": {"uid": 1}}

    msg = await mem_tool.ainvoke(
        {
            "action": "set",
            "kind": "directive",
            "key": "maint_notice",
            "content": "今晚 22:00 维护 15 分钟，用户询问异常时请主动说明",
            "ttl_hours": 4.0,
        },
        config=cfg,
    )
    assert "自动失效" in msg and "全站访客" in msg

    # Add an already-expired directive to verify automatic filtering.
    await store.upsert_memory(
        MemoryItem(
            owner_uid=1,
            kind="directive",
            key="old_notice",
            content="过期的旧口径",
            expires_at="2020-01-01T00:00:00+00:00",
        )
    )

    rt = V2Runtime(steward_store=store)
    visitor = CallerIdentity(uid=0, role=Role.VISITOR)
    pol = ApprovalPolicy(preset="strict")
    ctx = RunContext.from_caller(visitor, approval_policy=pol)
    enriched = await rt.enrich_run_context(visitor, ctx)
    assert enriched.approval_policy == pol
    assert any("maint_notice" in d for d in enriched.site_directives)
    assert not any("old_notice" in d for d in enriched.site_directives)

    blocks = _format_tail_context_sections(enriched)
    assert any("运营官临时口径" in b and "22:00 维护" in b for b in blocks)


def test_audit_regressions_cron_floor_immutable_schedule_action_and_mcp_policy() -> None:
    from agent.scheduling.service import validate_cron, validate_run_at
    from agent.v2.policy import ApprovalPolicy, is_immutable_confirm_tool, requires_confirmation
    from mcp_servers.blog.server import BlogMcpServer

    # Uneven cron must not bypass the 5-minute interval floor.
    ok_uneven, err_uneven = validate_cron("5,10,11 * * * *")
    assert not ok_uneven and "5 分钟" in err_uneven

    # Same-minute seconds must not wrap 1 year ahead after minute truncation.
    ref = datetime(2027, 1, 2, 9, 0, 5, tzinfo=UTC)
    ok_same_min, err_same_min, _ = validate_run_at("2027-01-02 17:00:45", now=ref)
    assert not ok_same_min and "1 分钟" in err_same_min

    # schedule_action is locked on the immutable confirmation floor.
    assert is_immutable_confirm_tool("schedule_action")
    trust = ApprovalPolicy(preset="trust", overrides=(("schedule_action", "auto"),))
    assert requires_confirmation(
        "schedule_action", {"action_kind": "publish_announcement"}, policy=trust
    )

    # MCP `standard` policy must exclude `schedule_action`.
    ext = SchedulerExtension(enabled=True, service=DbosSchedulerService(FakeDbosBackend()))
    extra = ext.build_tools(Role.ADMIN, BlogV1Client(base_url="http://x"))
    std_server = BlogMcpServer(
        client=BlogV1Client(base_url="http://x"),
        policy="standard",
        extra_tools=extra,
    )
    assert "schedule_action" not in std_server._tools
