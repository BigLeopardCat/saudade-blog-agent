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

from agent.scheduling.service import DbosSchedulerService, ScheduleKind, ScheduleRecord
from agent.v2.client import BlogV1Client
from agent.v2.state import Role, resolve_caller_uid
from config.settings import settings

ScheduleAction = Literal["list", "create", "pause", "resume", "trigger"]
ScheduleDispatcher = Callable[[str, str, str, str, str], Awaitable[str]]

_KIND_LABELS: dict[str, str] = {
    "reminder": "定时提醒",
    "site_digest": "站点巡检简报",
    "custom_brief": "定制巡检简报",
}


class ManageScheduleArgs(BaseModel):
    action: ScheduleAction = Field(
        ...,
        description=(
            "定时任务常规操作：list/create/pause/resume/trigger"
            "（取消请用 cancel_schedule）。"
        ),
    )
    name: str = Field(default="", description="create 时的任务名称（不超过 60 字）。")
    cron: str = Field(
        default="", description="5 段 Cron 表达式（Asia/Shanghai，最小间隔 5 分钟）。"
    )
    kind: ScheduleKind = Field(
        default="reminder",
        description="任务类型：reminder/site_digest/custom_brief。",
    )
    task_prompt: str = Field(default="", description="提醒正文或巡检关注点。")
    schedule_id: str = Field(
        default="", description="pause/resume/trigger 时的任务编号（sc_ 开头）。"
    )


class CancelScheduleArgs(BaseModel):
    schedule_id: str = Field(
        ..., min_length=3, description="要永久取消的定时任务编号（sc_ 开头）。"
    )


def _format_schedule_list(records: list[ScheduleRecord]) -> str:
    if not records:
        return "当前没有配置任何后台定时任务。"
    lines = [f"### 后台定时任务（共 {len(records)} 项，时区 Asia/Shanghai）"]
    for rec in records:
        kind_label = _KIND_LABELS.get(rec.kind, rec.kind)
        status_label = "运行中" if rec.status == "ACTIVE" else f"已暂停({rec.status})"
        last_part = f" | 上次触发：{rec.last_fired_at}" if rec.last_fired_at else ""
        prompt_part = f" — {rec.task_prompt[:80]}" if rec.task_prompt else ""
        lines.append(
            f"- `{rec.schedule_id}` **{rec.name}** [{kind_label} / {status_label}]"
            f" | Cron: `{rec.cron}`{last_part}{prompt_part}"
        )
    return "\n".join(lines)


def _caller_uid(config: RunnableConfig | None) -> int:
    return resolve_caller_uid(config)


async def _dispatch_via_service(
    service: DbosSchedulerService,
    *,
    owner_id: int,
    action: str,
    name: str,
    cron: str,
    kind: ScheduleKind,
    task_prompt: str,
    schedule_id: str,
) -> str:
    if action == "list":
        return _format_schedule_list(await service.list_for_owner(owner_id))
    if action == "create":
        rec, err = await service.create_for_owner(
            owner_id=owner_id,
            name=name,
            cron=cron,
            task_prompt=task_prompt,
            kind=kind,
        )
        if err is not None or rec is None:
            return f"创建定时任务失败：{err or '参数无效'}"
        kind_label = _KIND_LABELS.get(rec.kind, rec.kind)
        return (
            f"已创建定时任务 `{rec.schedule_id}`（**{rec.name}**，类型：{kind_label}，"
            f"Cron：`{rec.cron}`，时区：{rec.timezone}）。"
            "触发后将通过站内通知发送结果。"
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
    """Expose 1 coarse DBOS scheduling tool only when enabled AND backed by a real service."""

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
            kind: ScheduleKind = "reminder",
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
                    kind=kind,
                    task_prompt=task_prompt,
                    schedule_id=schedule_id,
                )
            if dispatcher is None:
                return "定时任务服务未就绪。"
            return await dispatcher(action, name, cron, task_prompt, schedule_id)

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
                    "管理 DBOS 定时提醒与巡检简报（查看/新建/暂停/恢复/试跑；"
                    "取消请用 cancel_schedule）。"
                ),
                args_schema=ManageScheduleArgs,
            ),
            StructuredTool.from_function(
                coroutine=cancel_schedule,
                name="cancel_schedule",
                description="永久取消并删除指定的 DBOS 后台定时任务（高危，弹确认卡）。",
                args_schema=CancelScheduleArgs,
            ),
        ]


def extract_schedule_items(records: list[ScheduleRecord]) -> list[dict[str, Any]]:
    """Serialize schedule records for the host `/api/chat/tasks` panel."""
    return [r.to_panel_dict() for r in records]
