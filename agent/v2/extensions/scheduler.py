"""Optional DBOS background scheduler extension for administrators.

Invariant: never expose a stub tool to the LLM. The extension stays disabled
unless an actual async scheduler dispatcher or ``DbosSchedulerService`` is
injected at runtime.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any, Literal

from langchain_core.runnables import RunnableConfig
from langchain_core.tools import BaseTool, StructuredTool
from pydantic import BaseModel, Field

from agent.scheduling.service import (
    ActionScheduleKind,
    DbosSchedulerService,
    ReadScheduleKind,
    ScheduleKind,
    ScheduleRecord,
)
from agent.v2.client import BlogV1Client
from agent.v2.state import Role, resolve_caller_uid
from config.settings import settings

ScheduleAction = Literal["list", "create", "pause", "resume", "trigger"]
ScheduleDispatcher = Callable[[str, str, str, str, str], Awaitable[str]]

_KIND_LABELS: dict[str, str] = {
    "reminder": "定时提醒",
    "site_digest": "站点巡检简报",
    "custom_brief": "定制巡检简报",
    "publish_announcement": "定时发布全站公告",
    "cleanup_notifications": "定时清理站内通知",
    "mark_notifications_read": "定时标已读通知",
    "publish_talk": "定时发布说说",
    "publish_article": "定时公开文章",
}


class ManageScheduleArgs(BaseModel):
    action: ScheduleAction = Field(..., description="list/create/pause/resume/trigger。")
    name: str = Field(default="", description="名称(≤60字)。")
    cron: str = Field(default="", description="5段Cron(间隔≥5分)。")
    run_at: str = Field(default="", description="一次性时间 YYYY-MM-DD HH:MM。")
    kind: ReadScheduleKind = Field(
        default="reminder", description="reminder/site_digest/custom_brief。"
    )
    task_prompt: str = Field(default="", description="提醒正文或巡检关注点。")
    schedule_id: str = Field(default="", description="任务ID(sc_开头)。")


class ScheduleActionArgs(BaseModel):
    action_kind: ActionScheduleKind = Field(
        ...,
        description="publish_announcement/cleanup_notifications/mark_notifications_read/publish_talk/publish_article。",
    )
    name: str = Field(..., min_length=1, max_length=60, description="任务名称。")
    cron: str = Field(default="", description="周期5段Cron(与run_at二选一)。")
    run_at: str = Field(default="", description="一次性时间 YYYY-MM-DD HH:MM(与cron二选一)。")
    title: str = Field(default="", description="公告/说说标题。")
    content: str = Field(default="", description="公告/说说正文。")
    article_id: int = Field(default=0, ge=0, description="待公开文章ID。")
    older_than_days: int = Field(default=0, ge=0, le=3650, description="清理天数阈值(0=全部)。")
    include_unread: bool = Field(default=False, description="清理通知是否含未读(默认否)。")


class CancelScheduleArgs(BaseModel):
    schedule_id: str = Field(..., min_length=3, description="任务ID(sc_开头)。")


def _format_schedule_list(records: list[ScheduleRecord]) -> str:
    if not records:
        return "当前没有配置任何后台定时任务。"
    lines = [f"### 后台定时任务（共 {len(records)} 项，时区 Asia/Shanghai）"]
    for rec in records:
        kind_label = _KIND_LABELS.get(rec.kind, rec.kind)
        status_label = "运行中" if rec.status == "ACTIVE" else f"已暂停({rec.status})"
        timing = (
            f"一次性：{rec.run_at}"
            if rec.one_shot and rec.run_at
            else f"Cron: `{rec.cron}`"
        )
        next_part = f" | 下次：{rec.next_run_at}" if rec.next_run_at and not rec.one_shot else ""
        last_part = f" | 上次：{rec.last_fired_at}" if rec.last_fired_at else ""
        prompt_part = f" — {rec.task_prompt[:80]}" if rec.task_prompt else ""
        lines.append(
            f"- `{rec.schedule_id}` **{rec.name}** [{kind_label} / {status_label}]"
            f" | {timing}{next_part}{last_part}{prompt_part}"
        )
    return "\n".join(lines)


def _caller_uid(config: RunnableConfig | None) -> int:
    return resolve_caller_uid(config)


def _validate_action_payload(
    action_kind: ActionScheduleKind,
    *,
    title: str,
    content: str,
    article_id: int,
    older_than_days: int,
    include_unread: bool,
) -> tuple[dict[str, Any] | None, str | None]:
    if action_kind == "publish_announcement":
        if not title.strip() or not content.strip():
            return None, "定时发布公告必须提供非空的 title（标题）和 content（正文）。"
        return {"title": title.strip(), "content": content.strip()}, None
    if action_kind == "publish_talk":
        if not content.strip():
            return None, "定时发布说说必须提供非空的 content（正文）。"
        return {"title": title.strip(), "content": content.strip()}, None
    if action_kind == "publish_article":
        if article_id <= 0:
            return None, "定时公开文章必须提供大于 0 的 article_id。"
        return {"article_id": article_id}, None
    if action_kind == "cleanup_notifications":
        return {
            "older_than_days": max(0, older_than_days),
            "include_unread": bool(include_unread),
            "skip_important": True,
            "preserve_announcements": True,
        }, None
    return {
        "older_than_days": max(0, older_than_days),
        "exclude_announcements": True,
    }, None


async def _dispatch_via_service(
    service: DbosSchedulerService,
    *,
    owner_id: int,
    action: str,
    name: str,
    cron: str,
    run_at: str,
    kind: ScheduleKind,
    task_prompt: str,
    schedule_id: str,
    action_payload: dict[str, Any] | None = None,
) -> str:
    if action == "list":
        return _format_schedule_list(await service.list_for_owner(owner_id))
    if action == "create":
        rec, err = await service.create_for_owner(
            owner_id=owner_id,
            name=name,
            cron=cron,
            run_at=run_at,
            task_prompt=task_prompt,
            kind=kind,
            action_payload=action_payload,
        )
        if err is not None or rec is None:
            return f"创建定时任务失败：{err or '参数无效'}"
        kind_label = _KIND_LABELS.get(rec.kind, rec.kind)
        timing = (
            f"一次性执行时间：`{rec.run_at}`（执行后自动清理）"
            if rec.one_shot and rec.run_at
            else f"Cron：`{rec.cron}`（下次：`{rec.next_run_at or '计算中'}`）"
        )
        return (
            f"已创建定时任务 `{rec.schedule_id}`（**{rec.name}**，类型：{kind_label}，"
            f"{timing}，时区：{rec.timezone}）。"
            "触发后将通过站内通知发送执行回执，你也可在对话框左侧「任务」面板查看或管理。"
        )
    if action == "pause":
        _, msg = await service.pause_for_owner(owner_id, schedule_id)
        return msg
    if action == "resume":
        _, msg = await service.resume_for_owner(owner_id, schedule_id)
        return msg
    if action == "cancel":
        _, msg = await service.cancel_for_owner(owner_id, schedule_id)
        return msg
    _, msg = await service.trigger_for_owner(owner_id, schedule_id)
    return msg


class SchedulerExtension:
    """Expose DBOS scheduling tools only when enabled AND backed by a real service."""

    name = "dbos_scheduler"

    def __init__(
        self,
        *,
        enabled: bool | None = None,
        dispatcher: ScheduleDispatcher | None = None,
        service: DbosSchedulerService | None = None,
    ) -> None:
        self._enabled = enabled
        self._dispatcher = dispatcher
        self._service = service

    def is_enabled(self) -> bool:
        flag = settings.scheduling_enabled if self._enabled is None else self._enabled
        return bool(flag and (self._service is not None or self._dispatcher is not None))

    def build_tools(self, role: Role, client: BlogV1Client) -> list[BaseTool]:
        _ = client
        if not role.is_admin or (self._service is None and self._dispatcher is None):
            return []
        service = self._service
        dispatcher = self._dispatcher

        async def manage_schedule(
            action: ScheduleAction,
            config: RunnableConfig,
            name: str = "",
            cron: str = "",
            run_at: str = "",
            kind: ReadScheduleKind = "reminder",
            task_prompt: str = "",
            schedule_id: str = "",
        ) -> str:
            if service is not None:
                return await _dispatch_via_service(
                    service,
                    owner_id=_caller_uid(config),
                    action=action,
                    name=name,
                    cron=cron,
                    run_at=run_at,
                    kind=kind,
                    task_prompt=task_prompt,
                    schedule_id=schedule_id,
                )
            if dispatcher is None:
                return "定时任务服务未就绪。"
            return await dispatcher(action, name, cron or run_at, task_prompt, schedule_id)

        async def schedule_action(
            action_kind: ActionScheduleKind,
            name: str,
            config: RunnableConfig,
            cron: str = "",
            run_at: str = "",
            title: str = "",
            content: str = "",
            article_id: int = 0,
            older_than_days: int = 0,
            include_unread: bool = False,
        ) -> str:
            payload, err = _validate_action_payload(
                action_kind,
                title=title,
                content=content,
                article_id=article_id,
                older_than_days=older_than_days,
                include_unread=include_unread,
            )
            if err is not None or payload is None:
                return f"创建定时执行任务失败：{err}"
            if service is not None:
                return await _dispatch_via_service(
                    service,
                    owner_id=_caller_uid(config),
                    action="create",
                    name=name,
                    cron=cron,
                    run_at=run_at,
                    kind=action_kind,
                    task_prompt=_KIND_LABELS.get(action_kind, action_kind),
                    schedule_id="",
                    action_payload=payload,
                )
            if dispatcher is None:
                return "定时任务服务未就绪。"
            return await dispatcher("create", name, cron or run_at, action_kind, "")

        async def cancel_schedule(
            schedule_id: str,
            config: RunnableConfig,
        ) -> str:
            if service is not None:
                return await _dispatch_via_service(
                    service,
                    owner_id=_caller_uid(config),
                    action="cancel",
                    name="",
                    cron="",
                    run_at="",
                    kind="reminder",
                    task_prompt="",
                    schedule_id=schedule_id,
                )
            if dispatcher is None:
                return "定时任务服务未就绪。"
            return await dispatcher("cancel", "", "", "", schedule_id)

        return [
            StructuredTool.from_function(
                coroutine=manage_schedule,
                name="manage_schedule",
                description=(
                    "查看/暂停/恢复/试跑定时任务，或创建定时提醒与巡检简报"
                    "（写动作请用 schedule_action，取消用 cancel_schedule）。"
                ),
                args_schema=ManageScheduleArgs,
            ),
            StructuredTool.from_function(
                coroutine=schedule_action,
                name="schedule_action",
                description="创建定时执行写任务（发公告/清通知/标已读/发说说/公开文章，支持一次性run_at或周期cron，需确认）。",
                args_schema=ScheduleActionArgs,
            ),
            StructuredTool.from_function(
                coroutine=cancel_schedule,
                name="cancel_schedule",
                description="永久取消并删除指定的 DBOS 后台定时任务（需确认）。",
                args_schema=CancelScheduleArgs,
            ),
        ]


def extract_schedule_items(records: list[ScheduleRecord]) -> list[dict[str, Any]]:
    """Serialize schedule records for the host `/api/chat/tasks` panel."""
    return [r.to_panel_dict() for r in records]
