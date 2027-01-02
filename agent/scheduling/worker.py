"""DBOS background scheduler worker entry point (`python -m agent.scheduling.worker`).

Runs as ``saudade-scheduler.service`` via ``scripts/serve_scheduler.sh``.
Executes read-only site digests, reminders, and pre-approved idempotent write actions,
then delivers results idempotently to ``POST /api/v1/admin/automation-results``.
"""

from __future__ import annotations

import hashlib
import logging
import os
import signal
import threading
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import httpx
from dbos import DBOS, DBOSConfig

from agent.scheduling.delegation_store import load_background_delegation
from agent.scheduling.readiness import READY_FILE, ready
from agent.scheduling.service import (
    ACTION_SCHEDULE_KINDS,
    SCHEDULED_WORKFLOW_NAME,
    SCHEDULER_APP_NAME,
    SCHEDULER_SCHEMA,
    SCHEDULER_TIMEZONE,
    resolve_scheduling_dsn,
)
from agent.v2.client import _host_base_url
from agent.v2.steward.pretriage import run_escalation_maintenance_sweep
from agent.v2.steward.store import PostgresStewardStore
from config.settings import settings
from utils.logging import setup_logging

logger = logging.getLogger(__name__)
_SHANGHAI = ZoneInfo(SCHEDULER_TIMEZONE)
_MAX_TITLE_CHARS = 80
_MAX_NOTICE_CHARS = 960


def build_run_id(workflow_id: str) -> str:
    """Derive an ASCII-safe `run_id` accepted by `/api/v1/admin/automation-results`."""
    digest = hashlib.sha256(workflow_id.encode("utf-8")).hexdigest()[:32]
    return f"dbos_{digest}"


def _truncate(text: str, limit: int) -> str:
    cleaned = text.replace("\x00", "").strip()
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: max(1, limit - 3)].rstrip() + "..."


def _fetch_site_json(
    client: httpx.Client,
    path: str,
    token: str,
    *,
    params: dict[str, Any] | None = None,
) -> dict[str, Any] | list[Any] | None:
    base = _host_base_url()
    try:
        resp = client.get(
            f"{base}{path}",
            params=params,
            headers={"Authorization": f"Bearer {token}"},
            timeout=10.0,
        )
        if resp.status_code != 200:
            logger.warning("[scheduler] GET %s returned HTTP %s", path, resp.status_code)
            return None
        payload = resp.json()
        data = payload.get("data") if isinstance(payload, dict) else None
        if isinstance(data, dict | list):
            return data
    except (httpx.HTTPError, ValueError):
        logger.warning("[scheduler] GET %s failed", path, exc_info=True)
    return None


def _render_digest_lines(
    overview: Mapping[str, Any] | None,
    diagnostics: Mapping[str, Any] | None,
    todos: list[Any] | None,
) -> list[str]:
    lines: list[str] = []
    if overview:
        lines.append(
            f"文章共 {overview.get('articles_total', 0)} 篇"
            f"（公开 {overview.get('articles_public', 0)} / "
            f"草稿私密 {overview.get('articles_draft', 0)}），"
            f"近 {overview.get('days', 7)} 天阅读 {overview.get('recent_views', 0)} 次；"
            f"待审评论 {overview.get('pending_comments', 0)} 条、"
            f"河灯留言 {overview.get('pending_guestbook', 0)} 条，"
            f"未完成待办 {overview.get('open_todos', 0)} 项。"
        )
    if diagnostics:
        raw_host = diagnostics.get("host")
        host: Mapping[str, Any] = raw_host if isinstance(raw_host, Mapping) else {}
        raw_mem = host.get("memory")
        mem: Mapping[str, Any] = raw_mem if isinstance(raw_mem, Mapping) else {}
        total_b = float(mem.get("totalBytes") or 0)
        avail_b = float(mem.get("availableBytes") or 0)
        mem_pct = ((total_b - avail_b) / total_b * 100.0) if total_b > 0 else 0.0
        cpu_pct = host.get("cpuPercent")
        cpu_str = f"{float(cpu_pct):.1f}%" if cpu_pct is not None else "采样中"
        services = diagnostics.get("services")
        svc_str = (
            " / ".join(
                f"{s.get('name')}={s.get('state')}"
                for s in services
                if isinstance(s, Mapping)
            )
            if isinstance(services, list)
            else ""
        )
        lines.append(
            f"主机状态：CPU {cpu_str}，内存占用 {mem_pct:.1f}%；"
            f"服务：{svc_str or '正常'}。"
        )
    if todos:
        preview = "；".join(
            f"#{t.get('id')} {t.get('text', '')}"
            for t in todos[:5]
            if isinstance(t, Mapping)
        )
        if preview:
            lines.append(f"近期未完成待办：{preview}")
    return lines


def collect_scheduled_payload(
    scheduled_time: datetime,
    context: Mapping[str, Any],
    *,
    http_client: httpx.Client | None = None,
    token_override: str | None = None,
) -> dict[str, str]:
    """Build title, summary notice content, and full result text for read/reminder runs."""
    owner_id = int(context.get("owner_id") or 0)
    name = str(context.get("name") or "定时任务").strip() or "定时任务"
    kind = str(context.get("kind") or "reminder").strip().lower()
    task_prompt = str(context.get("task_prompt") or "").strip()
    local_ts = scheduled_time.astimezone(_SHANGHAI).strftime("%Y-%m-%d %H:%M")

    if kind == "reminder":
        title = _truncate(f"定时提醒：{name}", _MAX_TITLE_CHARS)
        body = task_prompt or name
        full = f"触发时间：{local_ts}（Asia/Shanghai）\n提醒内容：{body}"
        return {"title": title, "content": _truncate(full, _MAX_NOTICE_CHARS), "result_text": full}

    token = token_override if token_override is not None else load_background_delegation(owner_id)
    lines: list[str] = [f"触发时间：{local_ts}（Asia/Shanghai）"]
    if task_prompt:
        lines.append(f"巡检目标：{task_prompt}")

    if not token:
        lines.append("提示：后台只读委托凭据尚未就绪或已过期，请在站点与泠月喵对话一次自动续期。")
    else:
        own_client = http_client is None
        client = http_client or httpx.Client(trust_env=False, timeout=10.0)
        try:
            ov = _fetch_site_json(client, "/api/v1/admin/overview", token, params={"days": 7})
            dg = _fetch_site_json(client, "/api/v1/admin/diagnostics", token)
            td = _fetch_site_json(client, "/api/v1/admin/todos", token, params={"limit": 5})
            digest_lines = _render_digest_lines(
                ov if isinstance(ov, Mapping) else None,
                dg if isinstance(dg, Mapping) else None,
                td if isinstance(td, list) else None,
            )
            if digest_lines:
                lines.extend(digest_lines)
            else:
                lines.append("本次未能拉取到站点指标，请检查主站状态或重新登录后刷新凭据。")
        finally:
            if own_client:
                client.close()

    title = _truncate(f"定时简报：{name}", _MAX_TITLE_CHARS)
    full_text = "\n".join(lines)
    return {
        "title": title,
        "content": _truncate(full_text, _MAX_NOTICE_CHARS),
        "result_text": full_text,
    }


def _dispatch_action_http(
    client: httpx.Client,
    *,
    base: str,
    token: str,
    kind: str,
    run_id: str,
    name: str,
    payload: Mapping[str, Any],
) -> tuple[str, str]:
    if kind == "publish_announcement":
        req_body = {
            "runId": run_id,
            "title": str(payload.get("title") or name).strip(),
            "content": str(payload.get("content") or "").strip(),
        }
        resp = client.post(
            f"{base}/api/protected/automation-announcements",
            headers={"Authorization": f"Bearer {token}"},
            json=req_body,
            timeout=15.0,
        )
        if resp.status_code >= 500:
            raise RuntimeError(
                f"transient HTTP {resp.status_code} publishing announcement: {resp.text[:160]}"
            )
        if resp.status_code != 200:
            return "failed", f"公告发布失败（HTTP {resp.status_code}）：{resp.text[:180]}"
        data = resp.json().get("data") or {}
        ann_id = data.get("announcementId")
        cnt = data.get("notificationCount", 0)
        return (
            "completed",
            f"已按计划发布全站公告 #{ann_id}《{req_body['title']}》，已同步推送给 {cnt} 位用户。",
        )

    req_body = _build_v1_automation_body(kind, payload)
    resp = client.post(
        f"{base}/api/v1/admin/automation-actions",
        headers={"Authorization": f"Bearer {token}", "Idempotency-Key": f"sched-{run_id}"},
        json=req_body,
        timeout=15.0,
    )
    if resp.status_code >= 500:
        raise RuntimeError(f"transient HTTP {resp.status_code} running {kind}: {resp.text[:160]}")
    if resp.status_code != 200:
        return "failed", f"后台动作执行失败（HTTP {resp.status_code}）：{resp.text[:180]}"
    data = resp.json().get("data") or {}
    return "completed", str(data.get("detail") or f"定时动作 `{kind}` 已完成。")


def execute_scheduled_action(
    scheduled_time: datetime,
    run_id: str,
    context: Mapping[str, Any],
    *,
    http_client: httpx.Client | None = None,
    token_override: str | None = None,
) -> dict[str, str]:
    """Execute a pre-approved typed write action idempotently and return receipt text."""
    owner_id = int(context.get("owner_id") or 0)
    name = str(context.get("name") or "定时任务").strip() or "定时任务"
    kind = str(context.get("kind") or "").strip().lower()
    raw_payload = context.get("action_payload")
    payload = dict(raw_payload) if isinstance(raw_payload, Mapping) else {}
    local_ts = scheduled_time.astimezone(_SHANGHAI).strftime("%Y-%m-%d %H:%M")

    if kind not in ACTION_SCHEDULE_KINDS:
        return collect_scheduled_payload(
            scheduled_time,
            context,
            http_client=http_client,
            token_override=token_override,
        )

    token = token_override if token_override is not None else load_background_delegation(owner_id)
    if not token:
        body = (
            f"触发时间：{local_ts}（Asia/Shanghai）\n"
            "执行未完成：后台委托凭据尚未就绪或已过期，请在站点与泠月喵对话一次自动续期。"
        )
        return {
            "title": _truncate(f"定时任务未执行：{name}", _MAX_TITLE_CHARS),
            "content": _truncate(body, _MAX_NOTICE_CHARS),
            "result_text": body,
            "status": "failed",
        }

    own_client = http_client is None
    client = http_client or httpx.Client(trust_env=False, timeout=15.0)
    try:
        status, detail = _dispatch_action_http(
            client,
            base=_host_base_url(),
            token=token,
            kind=kind,
            run_id=run_id,
            name=name,
            payload=payload,
        )
    except httpx.HTTPError as exc:
        raise RuntimeError(f"transient network error executing {kind}: {exc}") from exc
    except ValueError as exc:
        status, detail = "failed", f"后台动作响应解析失败：{exc}"
    finally:
        if own_client:
            client.close()

    full = f"触发时间：{local_ts}（Asia/Shanghai）\n执行结果：{detail}"
    return {
        "title": _truncate(f"定时执行回执：{name}", _MAX_TITLE_CHARS),
        "content": _truncate(full, _MAX_NOTICE_CHARS),
        "result_text": full,
        "status": status,
    }


def _build_v1_automation_body(kind: str, payload: Mapping[str, Any]) -> dict[str, Any]:
    if kind == "cleanup_notifications":
        return {
            "action": "cleanup_notifications",
            "older_than_days": max(0, int(payload.get("older_than_days") or 0)),
            "include_unread": bool(payload.get("include_unread", False)),
            "skip_important": True,
            "preserve_announcements": True,
        }
    if kind == "mark_notifications_read":
        return {
            "action": "mark_notifications_read",
            "older_than_days": max(0, int(payload.get("older_than_days") or 0)),
            "exclude_announcements": bool(payload.get("exclude_announcements", True)),
        }
    if kind == "publish_talk":
        return {
            "action": "publish_talk",
            "title": str(payload.get("title") or "").strip() or None,
            "content": str(payload.get("content") or "").strip(),
        }
    if kind == "publish_article":
        return {
            "action": "publish_article",
            "article_id": int(payload.get("article_id") or 0),
        }
    raise ValueError(f"Unsupported automation action kind: {kind}")


def deliver_scheduled_result(
    *,
    owner_id: int,
    schedule_id: str,
    run_id: str,
    title: str,
    content: str,
    result_text: str,
    status: str = "completed",
    http_client: httpx.Client | None = None,
    token_override: str | None = None,
) -> dict[str, Any]:
    """Idempotently deliver a scheduled task result via `/api/v1/admin/automation-results`."""
    token = token_override if token_override is not None else load_background_delegation(owner_id)
    if not token:
        raise RuntimeError(
            f"Missing background delegation token for owner_id={owner_id}; cannot deliver {run_id}"
        )
    base = _host_base_url()
    payload: dict[str, Any] = {
        "runId": run_id,
        "title": _truncate(title, _MAX_TITLE_CHARS),
        "content": _truncate(content, _MAX_NOTICE_CHARS),
        "resultText": _truncate(result_text, 60000),
        "status": status if status in {"completed", "failed"} else "completed",
    }
    if schedule_id.startswith("sc_") and len(schedule_id) == 35:
        payload["scheduleId"] = schedule_id

    own_client = http_client is None
    client = http_client or httpx.Client(trust_env=False, timeout=15.0)
    try:
        resp = client.post(
            f"{base}/api/v1/admin/automation-results",
            headers={"Authorization": f"Bearer {token}"},
            json=payload,
            timeout=15.0,
        )
        if resp.status_code != 200:
            raise RuntimeError(
                f"automation-results rejected HTTP {resp.status_code}: {resp.text[:240]}"
            )
        body = resp.json()
        return body if isinstance(body, dict) else {"raw": body}
    finally:
        if own_client:
            client.close()


@DBOS.step()
def _step_execute(scheduled_iso: str, run_id: str, context: dict[str, Any]) -> dict[str, str]:
    ts = datetime.fromisoformat(scheduled_iso)
    return execute_scheduled_action(ts, run_id, context)


@DBOS.step()
def _step_deliver(
    owner_id: int,
    schedule_id: str,
    run_id: str,
    rendered: dict[str, str],
) -> dict[str, Any]:
    return deliver_scheduled_result(
        owner_id=owner_id,
        schedule_id=schedule_id,
        run_id=run_id,
        title=rendered["title"],
        content=rendered["content"],
        result_text=rendered["result_text"],
        status=rendered.get("status", "completed"),
    )


@DBOS.step()
def _step_cleanup_one_shot(schedule_id: str) -> None:
    try:
        DBOS.delete_schedule(schedule_id)
        logger.info("[scheduler.worker] Cleaned up completed one-shot schedule=%s", schedule_id)
    except Exception:  # noqa: BLE001
        logger.warning(
            "[scheduler.worker] Failed to clean up one-shot schedule=%s",
            schedule_id,
            exc_info=True,
        )


def _parse_one_shot_target(raw: Any) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        dt = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
        return dt.replace(tzinfo=_SHANGHAI) if dt.tzinfo is None else dt.astimezone(_SHANGHAI)
    except ValueError:
        return None


@DBOS.workflow(name=SCHEDULED_WORKFLOW_NAME)
def saudade_scheduled_job(scheduled_time: datetime, context: Any) -> None:
    """Durable DBOS workflow executed on schedule or manual trigger."""
    ctx = dict(context) if isinstance(context, Mapping) else {}
    owner_id = int(ctx.get("owner_id") or 0)
    schedule_id = str(ctx.get("schedule_id") or "")
    wf_id = DBOS.workflow_id or f"{schedule_id}-{scheduled_time.isoformat()}"
    run_id = build_run_id(wf_id)
    one_shot = bool(ctx.get("one_shot"))
    target_dt = _parse_one_shot_target(ctx.get("run_at")) if one_shot else None
    fired_at = scheduled_time.astimezone(_SHANGHAI)
    is_early_manual = bool(target_dt and fired_at < target_dt - timedelta(minutes=2))
    is_stale_expired = bool(target_dt and fired_at > target_dt + timedelta(hours=24))
    logger.info(
        "[scheduler.worker] Running schedule=%s owner=%s wf=%s run_id=%s",
        schedule_id,
        owner_id,
        wf_id,
        run_id,
    )
    if is_stale_expired:
        name = str(ctx.get("name") or "定时任务")
        body = (
            f"原定一次性执行时间：{ctx.get('run_at')}（已超过 24 小时宽限期），"
            "为防止跨年或过期误触发，本次已自动跳过并清理该任务。"
        )
        rendered = {
            "title": _truncate(f"定时任务已过期跳过：{name}", _MAX_TITLE_CHARS),
            "content": _truncate(body, _MAX_NOTICE_CHARS),
            "result_text": body,
            "status": "failed",
        }
        _step_deliver(owner_id, schedule_id, run_id, rendered)
        if schedule_id.startswith("sc_"):
            _step_cleanup_one_shot(schedule_id)
        return

    rendered = _step_execute(scheduled_time.isoformat(), run_id, ctx)
    receipt = _step_deliver(owner_id, schedule_id, run_id, rendered)
    logger.info(
        "[scheduler.worker] Delivered schedule=%s run_id=%s receipt=%s",
        schedule_id,
        run_id,
        receipt.get("data", receipt),
    )
    succeeded = rendered.get("status", "completed") == "completed"
    if one_shot and succeeded and not is_early_manual and schedule_id.startswith("sc_"):
        _step_cleanup_one_shot(schedule_id)


class _SingleConnPool:
    """Per-call async connection provider safe across repeated `asyncio.run()` sweeps."""

    def __init__(self, conninfo: str) -> None:
        self._conninfo = conninfo.replace("postgresql+psycopg://", "postgresql://", 1)

    @asynccontextmanager
    async def connection(self) -> AsyncIterator[Any]:
        import psycopg
        from psycopg.rows import dict_row

        async with await psycopg.AsyncConnection.connect(
            self._conninfo, autocommit=True, row_factory=dict_row
        ) as conn:
            yield conn


def _start_pretriage_thread(
    stop_event: threading.Event,
    dsn: str,
) -> threading.Thread | None:
    if not settings.pretriage_enabled:
        return None
    interval = max(30, int(settings.pretriage_sweep_interval_seconds or 120))
    owner_uid = int(settings.pretriage_owner_uid or 1)

    def _loop() -> None:
        store = PostgresStewardStore(_SingleConnPool(dsn)) if dsn else None
        logger.info(
            "[scheduler.pretriage] started (interval=%ss, owner_uid=%s)",
            interval,
            owner_uid,
        )
        while not stop_event.is_set():
            try:
                sweep = run_escalation_maintenance_sweep(store=store, owner_uid=owner_uid)
                if sweep.expired_count or sweep.auto_approved_ids or sweep.blocked_unsafe_ids:
                    logger.info(
                        "[scheduler.pretriage] expired=%s auto_approved=%s blocked=%s held=%s",
                        sweep.expired_count,
                        sweep.auto_approved_ids,
                        sweep.blocked_unsafe_ids,
                        len(sweep.held_for_human_ids),
                    )
            except Exception:
                logger.warning("[scheduler.pretriage] sweep failed", exc_info=True)
            stop_event.wait(interval)

    thread = threading.Thread(target=_loop, name="saudade-pretriage", daemon=True)
    thread.start()
    return thread


def main() -> None:
    setup_logging()
    if not settings.scheduling_enabled:
        logger.warning("SCHEDULING_ENABLED is false; scheduler worker exiting cleanly.")
        return
    dsn = resolve_scheduling_dsn()
    if not dsn:
        raise RuntimeError("SCHEDULING_DSN or CHECKPOINT_DSN must be set to start scheduler worker")

    config: DBOSConfig = {
        "name": SCHEDULER_APP_NAME,
        "system_database_url": dsn,
        "dbos_system_schema": SCHEDULER_SCHEMA,
        "sys_db_pool_size": 4,
        "scheduler_polling_interval_sec": 10.0,
        "application_version": "v2",
        "run_migrations": True,
        "log_level": settings.log_level,
    }
    DBOS(config=config)
    DBOS.launch()
    logger.info(
        "Saudade DBOS scheduler worker started (app=%s, schema=%s, workflow=%s)",
        SCHEDULER_APP_NAME,
        SCHEDULER_SCHEMA,
        SCHEDULED_WORKFLOW_NAME,
    )

    stop_event = threading.Event()

    def _handle_stop(signum: int, _frame: Any) -> None:
        logger.info("Received signal %s; shutting down DBOS scheduler worker...", signum)
        stop_event.set()

    signal.signal(signal.SIGTERM, _handle_stop)
    signal.signal(signal.SIGINT, _handle_stop)
    pretriage_thread = _start_pretriage_thread(stop_event, dsn)
    ready_path = READY_FILE if os.getenv("SCHEDULER_CONTAINER_READINESS") == "1" else None
    try:
        with ready(ready_path):
            stop_event.wait()
    finally:
        stop_event.set()
        if pretriage_thread is not None:
            pretriage_thread.join(timeout=5.0)
        DBOS.destroy()
        logger.info("Saudade DBOS scheduler worker stopped.")


if __name__ == "__main__":
    main()
