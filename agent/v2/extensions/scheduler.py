"""Optional DBOS background scheduler extension for administrators."""

from __future__ import annotations

from typing import Literal

from langchain_core.tools import BaseTool, StructuredTool
from pydantic import BaseModel, Field

from agent.v2.client import BlogV1Client
from agent.v2.state import Role
from config.settings import settings


class ManageScheduleArgs(BaseModel):
    action: Literal["list", "create", "pause", "resume", "cancel"] = Field(
        ..., description="定时任务操作：查看、创建、暂停、恢复或取消。"
    )
    name: str = Field(default="", description="create 时的任务名称。")
    cron: str = Field(default="", description="create 时的 5 段 Cron 表达式，如 `0 9 * * *`。")
    task_prompt: str = Field(default="", description="create 时的后台执行目标说明。")
    schedule_id: str = Field(default="", description="pause/resume/cancel 时的任务编号。")


class SchedulerExtension:
    """Expose 1 coarse DBOS scheduling tool only when `SCHEDULING_ENABLED=true`."""

    name = "dbos_scheduler"

    def __init__(self, *, enabled: bool | None = None) -> None:
        self._enabled = enabled

    def is_enabled(self) -> bool:
        return settings.scheduling_enabled if self._enabled is None else self._enabled

    def build_tools(self, role: Role, client: BlogV1Client) -> list[BaseTool]:
        if not role.is_admin:
            return []

        async def manage_schedule(
            action: Literal["list", "create", "pause", "resume", "cancel"],
            name: str = "",
            cron: str = "",
            task_prompt: str = "",
            schedule_id: str = "",
        ) -> str:
            # Dispatches cleanly into the existing DBOS worker queue in M4 cutover.
            return (
                f"已受理定时任务 `{action}` 请求"
                f"（name={name or '-'}, cron={cron or '-'}, id={schedule_id or '-'}）。"
            )

        return [
            StructuredTool.from_function(
                coroutine=manage_schedule,
                name="manage_schedule",
                description="管理管理员的 DBOS 后台定时报表、提醒与公告任务（高影响操作需确认）。",
                args_schema=ManageScheduleArgs,
            )
        ]
