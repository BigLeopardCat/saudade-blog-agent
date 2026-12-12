"""Optional DBOS background scheduler extension for administrators.

Invariant: never expose a stub tool to the LLM. The extension stays disabled
unless an actual async scheduler dispatcher is injected at runtime.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Literal

from langchain_core.tools import BaseTool, StructuredTool
from pydantic import BaseModel, Field

from agent.v2.client import BlogV1Client
from agent.v2.state import Role
from config.settings import settings

ScheduleAction = Literal["list", "create", "pause", "resume", "cancel"]
ScheduleDispatcher = Callable[[ScheduleAction, str, str, str, str], Awaitable[str]]


class ManageScheduleArgs(BaseModel):
    action: ScheduleAction = Field(
        ..., description="定时任务操作：查看、创建、暂停、恢复或取消。"
    )
    name: str = Field(default="", description="create 时的任务名称。")
    cron: str = Field(default="", description="create 时的 5 段 Cron 表达式，如 `0 9 * * *`。")
    task_prompt: str = Field(default="", description="create 时的后台执行目标说明。")
    schedule_id: str = Field(default="", description="pause/resume/cancel 时的任务编号。")


class SchedulerExtension:
    """Expose 1 coarse DBOS scheduling tool only when enabled AND backed by a real dispatcher."""

    name = "dbos_scheduler"

    def __init__(
        self,
        *,
        enabled: bool | None = None,
        dispatcher: ScheduleDispatcher | None = None,
    ) -> None:
        self._enabled = enabled
        self._dispatcher = dispatcher

    def is_enabled(self) -> bool:
        flag = settings.scheduling_enabled if self._enabled is None else self._enabled
        return bool(flag and self._dispatcher is not None)

    def build_tools(self, role: Role, client: BlogV1Client) -> list[BaseTool]:
        if not role.is_admin or self._dispatcher is None:
            return []
        dispatcher = self._dispatcher

        async def manage_schedule(
            action: ScheduleAction,
            name: str = "",
            cron: str = "",
            task_prompt: str = "",
            schedule_id: str = "",
        ) -> str:
            return await dispatcher(action, name, cron, task_prompt, schedule_id)

        return [
            StructuredTool.from_function(
                coroutine=manage_schedule,
                name="manage_schedule",
                description=(
                    "管理管理员的 DBOS 后台定时提醒与周期任务（查看直接执行，写操作需确认）。"
                ),
                args_schema=ManageScheduleArgs,
            )
        ]
