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
    denied = await tools["manage_schedule"].ainvoke(
        {"action": "cancel", "schedule_id": sid}, config=cfg_owner2
    )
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

    cancelled = await tools["manage_schedule"].ainvoke(
        {"action": "cancel", "schedule_id": sid}, config=cfg_owner1
    )
    assert "已取消" in cancelled
    assert await service.list_for_owner(1) == []

    # Policy check: list is Tier 0, create/pause/resume/trigger execute directly (Tier 1),
    # and permanent cancel requires Tier 2 HITL.
    assert classify_risk("manage_schedule", {"action": "list"}) is RiskTier.TIER_0_READ
    for act in ("create", "pause", "resume", "trigger"):
        assert classify_risk("manage_schedule", {"action": act}) is RiskTier.TIER_1_LOW_WRITE
    assert classify_risk("manage_schedule", {"action": "cancel"}) is RiskTier.TIER_2_HIGH_WRITE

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
        if req.url.path == "/api/protected/automation-results":
            import json as _json

            seen_posts.append(_json.loads(req.content.decode("utf-8")))
            return httpx.Response(
                200,
                json={"code": 200, "data": {"notificationId": 77, "replayed": False}},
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
    assert receipt["code"] == 200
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
