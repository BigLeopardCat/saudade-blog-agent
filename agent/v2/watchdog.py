"""Zero-token deterministic health & capacity watchdog (with cooldown + optional webhook)."""

from __future__ import annotations

import logging
import shutil
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from agent.v2.client import _host_base_url
from agent.v2.steward.models import LedgerEntry
from agent.v2.steward.store import StewardStore

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class WatchdogConfig:
    owner_uid: int = 1
    disk_warn_pct: float = 85.0
    mem_warn_pct: float = 90.0
    cooldown_seconds: float = 1800.0
    webhook_url: str = ""
    internal_message_secret: str = ""
    backend_base: str = ""
    embedding_health_url: str = ""


@dataclass(frozen=True)
class WatchdogFinding:
    signature: str
    title: str
    detail: str
    is_recovery: bool = False


def read_memory_used_pct(meminfo_path: Path = Path("/proc/meminfo")) -> float | None:
    """Return host RAM utilization percentage from `/proc/meminfo`, or None if unavailable."""
    try:
        text = meminfo_path.read_text(encoding="utf-8")
    except OSError:
        return None
    vals: dict[str, int] = {}
    for line in text.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[0].endswith(":") and parts[1].isdigit():
            vals[parts[0][:-1]] = int(parts[1])
    total = vals.get("MemTotal", 0)
    avail = vals.get("MemAvailable", vals.get("MemFree", 0))
    if total <= 0:
        return None
    return round(max(0.0, (total - avail) / total * 100.0), 1)


def read_disk_used_pct(path: str = "/") -> float:
    usage = shutil.disk_usage(path)
    if usage.total <= 0:
        return 0.0
    return round(usage.used / usage.total * 100.0, 1)


async def _probe_http_ok(
    url: str, *, transport: httpx.AsyncBaseTransport | None = None
) -> tuple[bool, str]:
    try:
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(4.0), transport=transport, trust_env=False
        ) as client:
            resp = await client.get(url)
            if resp.is_success:
                return True, f"HTTP {resp.status_code}"
            return False, f"HTTP {resp.status_code}"
    except httpx.HTTPError as exc:
        return False, type(exc).__name__


async def _post_webhook(
    url: str,
    finding: WatchdogFinding,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
) -> bool:
    if not url.strip():
        return False
    payload: dict[str, Any] = {
        "msg_type": "text",
        "content": {"text": f"[Saudade 站点巡检] {finding.title}\n{finding.detail}"},
        "text": f"[Saudade 站点巡检] {finding.title}\n{finding.detail}",
        "signature": finding.signature,
        "recovery": finding.is_recovery,
    }
    try:
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(6.0), transport=transport, trust_env=False
        ) as client:
            resp = await client.post(url, json=payload)
            return resp.is_success
    except httpx.HTTPError:
        logger.warning(
            "[watchdog] webhook delivery failed for %s", finding.signature, exc_info=True
        )
        return False


async def _post_internal_notice(
    backend_base: str,
    secret: str,
    owner_uid: int,
    finding: WatchdogFinding,
    *,
    now_ts: float,
    transport: httpx.AsyncBaseTransport | None = None,
) -> bool:
    if not secret.strip() or owner_uid <= 0:
        return False
    base = (backend_base or _host_base_url()).rstrip("/")
    safe_sig = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in finding.signature)[:32]
    kind = "rec" if finding.is_recovery else "alt"
    idem_key = f"wd-{safe_sig}-{kind}-{int(now_ts // 300)}"
    title = f"[站点巡检] {finding.title}"[:60]
    payload: dict[str, Any] = {
        "from_user_id": owner_uid,
        "to_user_id": owner_uid,
        "title": title,
        "content": finding.detail[:400],
        "deliver_message": False,
        "notify": True,
        "notify_title": title,
        "notify_content": finding.detail[:400],
        "notify_link": "/dashboard/analytics",
        "sensitive": False,
        "notify_sensitive": False,
    }
    try:
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(6.0), transport=transport, trust_env=False
        ) as client:
            resp = await client.post(
                f"{base}/api/v1/internal/messages",
                json=payload,
                headers={
                    "Authorization": f"Bearer {secret.strip()}",
                    "Idempotency-Key": idem_key,
                },
            )
            return resp.is_success
    except httpx.HTTPError:
        logger.warning(
            "[watchdog] internal notice delivery failed for %s", finding.signature, exc_info=True
        )
        return False


class HealthWatchdog:
    """Deterministic 0-token site health & resource watchdog with cooldown & recovery alerts."""

    _STATE_KEY = "watchdog_active_alerts"

    def __init__(
        self,
        store: StewardStore,
        config: WatchdogConfig | None = None,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._store = store
        self._cfg = config or WatchdogConfig()
        self._transport = transport
        self._active_alerts: dict[str, float] = {}
        self._state_loaded = False

    async def _load_active_alerts(self) -> None:
        if self._state_loaded:
            return
        self._state_loaded = True
        saved = await self._store.get_state(self._cfg.owner_uid, self._STATE_KEY)
        if isinstance(saved, dict):
            alerts = saved.get("alerts")
            if isinstance(alerts, dict):
                self._active_alerts = {
                    str(k): float(v)
                    for k, v in alerts.items()
                    if isinstance(v, (int, float))
                }

    async def _save_active_alerts(self) -> None:
        await self._store.set_state(
            self._cfg.owner_uid,
            self._STATE_KEY,
            {"alerts": dict(self._active_alerts)},
        )

    async def _collect_current_issues(
        self,
        *,
        disk_pct: float | None = None,
        mem_pct: float | None = None,
    ) -> dict[str, WatchdogFinding]:
        issues: dict[str, WatchdogFinding] = {}
        d_pct = read_disk_used_pct() if disk_pct is None else disk_pct
        if d_pct >= self._cfg.disk_warn_pct:
            issues["host:disk_high"] = WatchdogFinding(
                signature="host:disk_high",
                title=f"磁盘占用过高（{d_pct:.1f}%）",
                detail=(
                    f"根分区磁盘占用已达 {d_pct:.1f}%"
                    f"（阈值 {self._cfg.disk_warn_pct:.0f}%），建议清理旧构建缓存或日志。"
                ),
            )
        m_pct = read_memory_used_pct() if mem_pct is None else mem_pct
        if m_pct is not None and m_pct >= self._cfg.mem_warn_pct:
            issues["host:mem_high"] = WatchdogFinding(
                signature="host:mem_high",
                title=f"内存占用过高（{m_pct:.1f}%）",
                detail=f"主机内存占用已达 {m_pct:.1f}%（阈值 {self._cfg.mem_warn_pct:.0f}%）。",
            )
        backend = (self._cfg.backend_base or _host_base_url()).rstrip("/")
        ok_rust, detail_rust = await _probe_http_ok(
            f"{backend}/api/health/ready", transport=self._transport
        )
        if not ok_rust:
            issues["svc:rust_down"] = WatchdogFinding(
                signature="svc:rust_down",
                title="Rust 博客后端就绪检查失败",
                detail=f"GET {backend}/api/health/ready 返回 {detail_rust}。",
            )
        emb = self._cfg.embedding_health_url.strip()
        if emb:
            ok_emb, detail_emb = await _probe_http_ok(emb, transport=self._transport)
            if not ok_emb:
                issues["svc:embedding_down"] = WatchdogFinding(
                    signature="svc:embedding_down",
                    title="本地向量嵌入服务异常",
                    detail=f"GET {emb} 返回 {detail_emb}，检索已自动降级为关键词模式。",
                )
        return issues

    async def run_once(
        self,
        *,
        now_ts: float | None = None,
        disk_pct: float | None = None,
        mem_pct: float | None = None,
    ) -> list[WatchdogFinding]:
        """Run one 0-token check; emit alerts/recoveries respecting cooldown."""
        await self._load_active_alerts()
        now = time.time() if now_ts is None else now_ts
        current = await self._collect_current_issues(disk_pct=disk_pct, mem_pct=mem_pct)
        emitted: list[WatchdogFinding] = []
        changed = False

        for sig, finding in current.items():
            last_sent = self._active_alerts.get(sig)
            if last_sent is None or (now - last_sent) >= self._cfg.cooldown_seconds:
                self._active_alerts[sig] = now
                emitted.append(finding)
                changed = True

        recovered = [sig for sig in list(self._active_alerts) if sig not in current]
        for sig in recovered:
            self._active_alerts.pop(sig, None)
            changed = True
            emitted.append(
                WatchdogFinding(
                    signature=sig,
                    title=f"告警已恢复（{sig}）",
                    detail=f"巡检项 {sig} 已恢复正常状态。",
                    is_recovery=True,
                )
            )

        if changed:
            await self._save_active_alerts()

        for item in emitted:
            action_taken = "ledger_only"
            if self._cfg.webhook_url:
                ok = await _post_webhook(self._cfg.webhook_url, item, transport=self._transport)
                action_taken = "webhook" if ok else "webhook_failed"
            elif self._cfg.internal_message_secret.strip():
                ok = await _post_internal_notice(
                    self._cfg.backend_base,
                    self._cfg.internal_message_secret,
                    self._cfg.owner_uid,
                    item,
                    now_ts=now,
                    transport=self._transport,
                )
                action_taken = "internal_notice" if ok else "internal_notice_failed"
            await self._store.append_ledger(
                LedgerEntry(
                    owner_uid=self._cfg.owner_uid,
                    trigger_type="heartbeat",
                    category="ops",
                    autonomy_level="L0",
                    summary=f"[巡检] {item.title}",
                    target_ref=item.signature,
                    action_taken=action_taken,
                )
            )
        return emitted
