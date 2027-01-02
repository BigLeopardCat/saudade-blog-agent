"""Control-plane DBOSClient service for administrator scheduled tasks."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import secrets
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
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

ReadScheduleKind = Literal["reminder", "site_digest", "custom_brief"]
ActionScheduleKind = Literal[
    "publish_announcement",
    "cleanup_notifications",
    "mark_notifications_read",
    "publish_talk",
    "publish_article",
]
ScheduleKind = Literal[
    "reminder",
    "site_digest",
    "custom_brief",
    "publish_announcement",
    "cleanup_notifications",
    "mark_notifications_read",
    "publish_talk",
    "publish_article",
]
READ_SCHEDULE_KINDS: frozenset[str] = frozenset({"reminder", "site_digest", "custom_brief"})
ACTION_SCHEDULE_KINDS: frozenset[str] = frozenset(
    {
        "publish_announcement",
        "cleanup_notifications",
        "mark_notifications_read",
        "publish_talk",
        "publish_article",
    }
)
VALID_SCHEDULE_KINDS: frozenset[str] = READ_SCHEDULE_KINDS | ACTION_SCHEDULE_KINDS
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


def _compute_next_run_at(
    *,
    cron: str,
    status: str,
    one_shot: bool,
    run_at: str | None,
) -> str | None:
    if status.upper() != "ACTIVE":
        return None
    if one_shot and run_at:
        try:
            target = datetime.fromisoformat(run_at.replace("Z", "+00:00"))
            target = (
                target.replace(tzinfo=_SHANGHAI)
                if target.tzinfo is None
                else target.astimezone(_SHANGHAI)
            )
            if target <= datetime.now(_SHANGHAI):
                return None
        except ValueError:
            return None
        return run_at
    if not cron:
        return None
    try:
        it = croniter(cron, datetime.now(_SHANGHAI))
        nxt = it.get_next(datetime)
        return nxt.isoformat(timespec="seconds") if isinstance(nxt, datetime) else str(nxt)
    except Exception:  # noqa: BLE001
        return None


def _summarize_action(kind: str, task_prompt: str, payload: Mapping[str, Any] | None) -> str:
    p = payload if isinstance(payload, Mapping) else {}
    if kind == "publish_announcement":
        title = str(p.get("title") or "").strip()
        return f"定时发布全站公告《{title}》" if title else "定时发布全站公告"
    if kind == "cleanup_notifications":
        days = int(p.get("older_than_days") or 0)
        scope = "含未读" if p.get("include_unread") else "仅已读"
        age = f"{days} 天前" if days > 0 else "全部"
        return f"自动清理{age}非公告/非标星通知（{scope}）"
    if kind == "mark_notifications_read":
        days = int(p.get("older_than_days") or 0)
        age = f"{days} 天前" if days > 0 else "全部"
        return f"自动将{age}非公告未读通知标为已读"
    if kind == "publish_talk":
        content = str(p.get("content") or "").strip()[:60]
        return f"定时发布说说：{content}" if content else "定时发布说说"
    if kind == "publish_article":
        aid = int(p.get("article_id") or 0)
        return f"定时公开文章 #{aid}" if aid > 0 else "定时公开文章"
    return task_prompt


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
    one_shot: bool = False
    run_at: str | None = None
    next_run_at: str | None = None
    action_payload: dict[str, Any] | None = None

    def to_panel_dict(self) -> dict[str, Any]:
        next_at = self.next_run_at or _compute_next_run_at(
            cron=self.cron,
            status=self.status,
            one_shot=self.one_shot,
            run_at=self.run_at,
        )
        instruction = _summarize_action(self.kind, self.task_prompt, self.action_payload)
        return {
            "id": self.schedule_id,
            "schedule_id": self.schedule_id,
            "title": self.name,
            "name": self.name,
            "instruction": instruction,
            "task_prompt": self.task_prompt,
            "kind": self.kind,
            "cron": "" if self.one_shot else self.cron,
            "one_shot": self.one_shot,
            "run_at": self.run_at,
            "next_run_at": next_at,
            "status": self.status.lower(),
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
    prev = it.get_next(datetime)
    for _ in range(48):
        nxt = it.get_next(datetime)
        if (nxt - prev).total_seconds() < MIN_INTERVAL_SECONDS:
            return False, "为防止站内通知刷屏，定时任务最小间隔不能短于 5 分钟。"
        if (nxt - base).total_seconds() >= 86400:
            break
        prev = nxt
    return True, cleaned


def validate_run_at(raw: str, *, now: datetime | None = None) -> tuple[bool, str, str]:
    """Validate a one-shot timestamp (Asia/Shanghai) and return `(ok, iso_or_err, cron)`."""
    cleaned = raw.strip()
    if not cleaned:
        return False, "一次性执行时间不能为空。", ""
    normalized = cleaned.replace(" ", "T", 1) if " " in cleaned and "T" not in cleaned else cleaned
    if normalized.endswith("Z"):
        normalized = normalized[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(normalized)
    except ValueError:
        return (
            False,
            "一次性执行时间格式无效，请使用 `YYYY-MM-DD HH:MM`（如 `2027-01-02 09:00`）。",
            "",
        )
    dt = dt.replace(tzinfo=_SHANGHAI) if dt.tzinfo is None else dt.astimezone(_SHANGHAI)
    # 5-field cron has minute precision: normalize to exact minute before validating future delta.
    dt_min = dt.replace(second=0, microsecond=0)
    ref = (now or datetime.now(_SHANGHAI)).astimezone(_SHANGHAI)
    if dt_min < ref + timedelta(minutes=1):
        return False, "一次性执行时间必须晚于当前时间至少 1 分钟（按整分钟触发）。", ""
    if dt_min > ref + timedelta(days=365):
        return False, "一次性执行时间不能超过未来 365 天。", ""
    cron_expr = f"{dt_min.minute} {dt_min.hour} {dt_min.day} {dt_min.month} *"
    return True, dt_min.isoformat(timespec="seconds"), cron_expr


def _compute_version(raw: Mapping[str, Any], ctx: Mapping[str, Any]) -> str:
    payload = json.dumps(
        {
            "schedule_name": raw.get("schedule_name", ""),
            "schedule": raw.get("schedule", ""),
            "status": raw.get("status", ""),
            "name": ctx.get("name", ""),
            "kind": ctx.get("kind", ""),
            "task_prompt": ctx.get("task_prompt", ""),
            "one_shot": bool(ctx.get("one_shot", False)),
            "run_at": ctx.get("run_at") or "",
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
    one_shot = bool(ctx.get("one_shot", False))
    run_at_raw = ctx.get("run_at")
    run_at = str(run_at_raw) if isinstance(run_at_raw, str) and run_at_raw.strip() else None
    cron = str(raw.get("schedule") or "")
    raw_payload = ctx.get("action_payload")
    action_payload = dict(raw_payload) if isinstance(raw_payload, Mapping) else None
    return ScheduleRecord(
        schedule_id=schedule_id,
        owner_id=owner_raw,
        name=str(ctx.get("name") or schedule_id),
        cron=cron,
        kind=kind,
        task_prompt=str(ctx.get("task_prompt") or ""),
        status=status,
        timezone=str(raw.get("cron_timezone") or SCHEDULER_TIMEZONE),
        last_fired_at=str(last_fired) if last_fired else None,
        version=_compute_version(raw, ctx),
        one_shot=one_shot,
        run_at=run_at,
        next_run_at=_compute_next_run_at(
            cron=cron, status=status, one_shot=one_shot, run_at=run_at
        ),
        action_payload=action_payload,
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
        cron: str = "",
        task_prompt: str = "",
        kind: ScheduleKind = "reminder",
        run_at: str = "",
        action_payload: Mapping[str, Any] | None = None,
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

        one_shot = False
        resolved_run_at: str | None = None
        if run_at.strip():
            ok, iso_or_err, cron_expr = validate_run_at(run_at)
            if not ok:
                return None, iso_or_err
            one_shot = True
            resolved_run_at = iso_or_err
        else:
            ok, cron_expr = validate_cron(cron)
            if not ok:
                return None, cron_expr

        existing = await self.list_for_owner(owner_id)
        if len(existing) >= MAX_SCHEDULES_PER_OWNER:
            return None, f"最多同时维护 {MAX_SCHEDULES_PER_OWNER} 个定时任务，请先取消旧任务。"

        payload_dict = dict(action_payload) if isinstance(action_payload, Mapping) else {}
        schedule_id = f"sc_{secrets.token_hex(16)}"
        context: dict[str, Any] = {
            "owner_id": owner_id,
            "schedule_id": schedule_id,
            "name": clean_name,
            "kind": kind,
            "task_prompt": clean_prompt,
            "one_shot": one_shot,
            "run_at": resolved_run_at,
        }
        if payload_dict:
            context["action_payload"] = payload_dict
        await asyncio.to_thread(
            self._backend.create_schedule,
            schedule_name=schedule_id,
            workflow_name=SCHEDULED_WORKFLOW_NAME,
            schedule=cron_expr,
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
                cron=cron_expr,
                kind=kind,
                task_prompt=clean_prompt,
                status="ACTIVE",
                timezone=SCHEDULER_TIMEZONE,
                last_fired_at=None,
                version=_compute_version(
                    {"schedule_name": schedule_id, "schedule": cron_expr, "status": "ACTIVE"},
                    context,
                ),
                one_shot=one_shot,
                run_at=resolved_run_at,
                next_run_at=_compute_next_run_at(
                    cron=cron_expr,
                    status="ACTIVE",
                    one_shot=one_shot,
                    run_at=resolved_run_at,
                ),
                action_payload=payload_dict or None,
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
        if rec.one_shot and rec.run_at:
            try:
                target = datetime.fromisoformat(rec.run_at.replace("Z", "+00:00"))
                target = (
                    target.replace(tzinfo=_SHANGHAI)
                    if target.tzinfo is None
                    else target.astimezone(_SHANGHAI)
                )
                if target <= datetime.now(_SHANGHAI):
                    return (
                        False,
                        (
                            f"一次性定时任务 `{rec.schedule_id}` 原定时间已过，"
                            "无法恢复，请重新创建或删除。"
                        ),
                    )
            except ValueError:
                pass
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
