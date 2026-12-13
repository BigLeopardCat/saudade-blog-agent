"""Control-plane DBOSClient service for administrator scheduled tasks."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import secrets
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal, Protocol
from zoneinfo import ZoneInfo

from croniter import croniter

from config.settings import settings

logger = logging.getLogger(__name__)

SCHEDULER_APP_NAME = "saudade-agent-scheduler"
SCHEDULER_SCHEMA = "saudade_automations"
SCHEDULED_WORKFLOW_NAME = "saudade_scheduled_job"
SCHEDULER_TIMEZONE = "Asia/Shanghai"
MIN_INTERVAL_SECONDS = 300
MAX_SCHEDULES_PER_OWNER = 20

ScheduleKind = Literal["reminder", "site_digest", "custom_brief"]
VALID_SCHEDULE_KINDS: frozenset[str] = frozenset({"reminder", "site_digest", "custom_brief"})
_SHANGHAI = ZoneInfo(SCHEDULER_TIMEZONE)


class ScheduleBackend(Protocol):
    """Minimal subset of ``dbos.DBOSClient`` used by the scheduler control plane."""

    def list_schedules(
        self,
        *,
        status: Any = None,
        workflow_name: Any = None,
        schedule_name_prefix: Any = None,
        application_name: Any = None,
    ) -> list[Any]: ...

    def get_schedule(self, name: str) -> Any: ...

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
    ) -> None: ...

    def pause_schedule(self, name: str) -> None: ...

    def resume_schedule(self, name: str) -> None: ...

    def delete_schedule(self, name: str) -> None: ...

    def trigger_schedule(self, schedule_name: str) -> Any: ...

    def destroy(self) -> None: ...


@dataclass(frozen=True)
class ScheduleRecord:
    """Sanitized administrator schedule view shared by tools and `/automations`."""

    schedule_id: str
    owner_id: int
    name: str
    cron: str
    kind: ScheduleKind
    task_prompt: str
    status: str
    timezone: str
    last_fired_at: str | None
    version: str

    def to_panel_dict(self) -> dict[str, Any]:
        return {
            "schedule_id": self.schedule_id,
            "name": self.name,
            "cron": self.cron,
            "kind": self.kind,
            "task_prompt": self.task_prompt,
            "status": self.status,
            "timezone": self.timezone,
            "last_fired_at": self.last_fired_at,
            "version": self.version,
        }


def normalize_dbos_dsn(raw: str) -> str:
    """Convert standard Postgres URLs to SQLAlchemy ``postgresql+psycopg://`` form."""
    cleaned = raw.strip()
    if not cleaned:
        return ""
    if cleaned.startswith("postgres://"):
        return "postgresql+psycopg://" + cleaned[len("postgres://") :]
    if cleaned.startswith("postgresql://"):
        return "postgresql+psycopg://" + cleaned[len("postgresql://") :]
    return cleaned


def resolve_scheduling_dsn() -> str:
    """Return the normalized DSN for DBOS (falls back to ``CHECKPOINT_DSN``)."""
    raw = settings.scheduling_dsn.strip() or settings.checkpoint_dsn.strip()
    return normalize_dbos_dsn(raw)


def validate_cron(expr: str) -> tuple[bool, str]:
    """Validate a 5-field cron expression and reject intervals shorter than 5 minutes."""
    cleaned = " ".join(expr.strip().split())
    parts = cleaned.split(" ")
    if len(parts) != 5:
        return False, "Cron 表达式必须为标准 5 段格式（分 时 日 月 周），例如 `0 9 * * *`。"
    if not croniter.is_valid(cleaned):
        return False, f"无效的 Cron 表达式：`{cleaned}`。"
    base = datetime(2026, 1, 1, 0, 0, tzinfo=_SHANGHAI)
    it = croniter(cleaned, base)
    first = it.get_next(datetime)
    second = it.get_next(datetime)
    if (second - first).total_seconds() < MIN_INTERVAL_SECONDS:
        return False, "为防止站内通知刷屏，定时任务最小间隔不能短于 5 分钟。"
    return True, cleaned


def _compute_version(raw: Mapping[str, Any], ctx: Mapping[str, Any]) -> str:
    payload = json.dumps(
        {
            "schedule_name": raw.get("schedule_name", ""),
            "schedule": raw.get("schedule", ""),
            "status": raw.get("status", ""),
            "name": ctx.get("name", ""),
            "kind": ctx.get("kind", ""),
            "task_prompt": ctx.get("task_prompt", ""),
        },
        sort_keys=True,
        ensure_ascii=False,
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _parse_record(raw: Any) -> ScheduleRecord | None:
    if not isinstance(raw, Mapping):
        return None
    ctx = raw.get("context")
    if not isinstance(ctx, Mapping):
        return None
    owner_raw = ctx.get("owner_id")
    if not isinstance(owner_raw, int) or owner_raw <= 0:
        return None
    schedule_id = str(raw.get("schedule_name") or ctx.get("schedule_id") or "").strip()
    if not schedule_id.startswith("sc_"):
        return None
    raw_kind = str(ctx.get("kind") or "reminder").strip().lower()
    kind: ScheduleKind = (
        raw_kind  # type: ignore[assignment]
        if raw_kind in VALID_SCHEDULE_KINDS
        else "reminder"
    )
    status = str(raw.get("status") or "ACTIVE").upper()
    last_fired = raw.get("last_fired_at")
    return ScheduleRecord(
        schedule_id=schedule_id,
        owner_id=owner_raw,
        name=str(ctx.get("name") or schedule_id),
        cron=str(raw.get("schedule") or ""),
        kind=kind,
        task_prompt=str(ctx.get("task_prompt") or ""),
        status=status,
        timezone=str(raw.get("cron_timezone") or SCHEDULER_TIMEZONE),
        last_fired_at=str(last_fired) if last_fired else None,
        version=_compute_version(raw, ctx),
    )


class DbosSchedulerService:
    """Async wrapper around ``DBOSClient`` for per-administrator schedule lifecycle."""

    def __init__(self, backend: ScheduleBackend) -> None:
        self._backend = backend

    @classmethod
    def from_dsn(cls, dsn: str | None = None) -> DbosSchedulerService | None:
        url = normalize_dbos_dsn(dsn or resolve_scheduling_dsn())
        if not url:
            return None
        from dbos import DBOSClient

        client = DBOSClient(
            system_database_url=url,
            dbos_system_schema=SCHEDULER_SCHEMA,
            application_name=SCHEDULER_APP_NAME,
            system_database_pool_size=2,
        )
        return cls(client)

    async def aclose(self) -> None:
        await asyncio.to_thread(self._backend.destroy)

    async def list_for_owner(self, owner_id: int) -> list[ScheduleRecord]:
        if owner_id <= 0:
            return []
        rows = await asyncio.to_thread(
            self._backend.list_schedules,
            workflow_name=SCHEDULED_WORKFLOW_NAME,
            application_name=SCHEDULER_APP_NAME,
        )
        records = [
            rec
            for row in rows
            if (rec := _parse_record(row)) is not None and rec.owner_id == owner_id
        ]
        records.sort(key=lambda r: (r.status != "ACTIVE", r.name, r.schedule_id))
        return records

    async def _get_owned(self, owner_id: int, schedule_id: str) -> ScheduleRecord | None:
        sid = schedule_id.strip()
        if not sid:
            return None
        raw = await asyncio.to_thread(self._backend.get_schedule, sid)
        rec = _parse_record(raw)
        if rec is None or rec.owner_id != owner_id:
            return None
        return rec

    async def create_for_owner(
        self,
        *,
        owner_id: int,
        name: str,
        cron: str,
        task_prompt: str,
        kind: ScheduleKind = "reminder",
    ) -> tuple[ScheduleRecord | None, str | None]:
        clean_name = name.strip()
        clean_prompt = task_prompt.strip()
        if owner_id <= 0:
            return None, "无法识别当前管理员身份。"
        if not clean_name or len(clean_name) > 60:
            return None, "任务名称不能为空且不能超过 60 字。"
        if len(clean_prompt) > 500:
            return None, "任务说明不能超过 500 字。"
        if kind == "reminder" and not clean_prompt:
            clean_prompt = clean_name
        ok, cron_or_err = validate_cron(cron)
        if not ok:
            return None, cron_or_err

        existing = await self.list_for_owner(owner_id)
        if len(existing) >= MAX_SCHEDULES_PER_OWNER:
            return None, f"最多同时维护 {MAX_SCHEDULES_PER_OWNER} 个定时任务，请先取消旧任务。"

        schedule_id = f"sc_{secrets.token_hex(16)}"
        context = {
            "owner_id": owner_id,
            "schedule_id": schedule_id,
            "name": clean_name,
            "kind": kind,
            "task_prompt": clean_prompt,
        }
        await asyncio.to_thread(
            self._backend.create_schedule,
            schedule_name=schedule_id,
            workflow_name=SCHEDULED_WORKFLOW_NAME,
            schedule=cron_or_err,
            context=context,
            automatic_backfill=False,
            cron_timezone=SCHEDULER_TIMEZONE,
            application_name=SCHEDULER_APP_NAME,
        )
        created = await self._get_owned(owner_id, schedule_id)
        if created is None:
            created = ScheduleRecord(
                schedule_id=schedule_id,
                owner_id=owner_id,
                name=clean_name,
                cron=cron_or_err,
                kind=kind,
                task_prompt=clean_prompt,
                status="ACTIVE",
                timezone=SCHEDULER_TIMEZONE,
                last_fired_at=None,
                version=_compute_version(
                    {"schedule_name": schedule_id, "schedule": cron_or_err, "status": "ACTIVE"},
                    context,
                ),
            )
        return created, None

    async def pause_for_owner(self, owner_id: int, schedule_id: str) -> tuple[bool, str]:
        rec = await self._get_owned(owner_id, schedule_id)
        if rec is None:
            return False, f"未找到属于当前管理员的定时任务 `{schedule_id}`。"
        await asyncio.to_thread(self._backend.pause_schedule, rec.schedule_id)
        return True, f"已暂停定时任务 `{rec.schedule_id}`（{rec.name}）。"

    async def resume_for_owner(self, owner_id: int, schedule_id: str) -> tuple[bool, str]:
        rec = await self._get_owned(owner_id, schedule_id)
        if rec is None:
            return False, f"未找到属于当前管理员的定时任务 `{schedule_id}`。"
        await asyncio.to_thread(self._backend.resume_schedule, rec.schedule_id)
        return True, f"已恢复定时任务 `{rec.schedule_id}`（{rec.name}，Cron `{rec.cron}`）。"

    async def cancel_for_owner(
        self,
        owner_id: int,
        schedule_id: str,
        *,
        expected_version: str = "",
    ) -> tuple[bool, str]:
        rec = await self._get_owned(owner_id, schedule_id)
        if rec is None:
            return False, f"未找到属于当前管理员的定时任务 `{schedule_id}`。"
        if expected_version and rec.version != expected_version:
            return False, "定时任务状态已变化，请刷新后重试。"
        await asyncio.to_thread(self._backend.delete_schedule, rec.schedule_id)
        return True, f"已取消并移除定时任务 `{rec.schedule_id}`（{rec.name}）。"

    async def trigger_for_owner(self, owner_id: int, schedule_id: str) -> tuple[bool, str]:
        rec = await self._get_owned(owner_id, schedule_id)
        if rec is None:
            return False, f"未找到属于当前管理员的定时任务 `{schedule_id}`。"
        handle = await asyncio.to_thread(self._backend.trigger_schedule, rec.schedule_id)
        wf_id = getattr(handle, "workflow_id", "")
        return (
            True,
            f"已立即触发定时任务 `{rec.schedule_id}`（{rec.name}），"
            f"后台工作流 `{wf_id or 'enqueued'}` 执行完成后将推送站内通知。",
        )
