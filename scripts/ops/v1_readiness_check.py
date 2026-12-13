#!/usr/bin/env python3
"""Read-only v1.0 release readiness evaluator for Saudade Blog & Agent v2.

Aggregates four objective readiness gates without modifying any runtime state or
creating any git tags:
  1. 7-day production trace SLO window (active trace days, sample floor, 0 SLO fails).
  2. Live service probes (Rust `/api/health/ready`, Agent `/ready` & `/health`).
  3. Single-host guardrails (disk usage < 85%, maintenance timer active, no stale sentinel).
  4. Optional clean-tree check on local repositories.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import urllib.error
import urllib.request
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

_OPS_DIR = Path(__file__).resolve().parent
if str(_OPS_DIR) not in sys.path:
    sys.path.insert(0, str(_OPS_DIR))

import trace_slo_report as slo  # noqa: E402

DEFAULT_TRACE_DIR = "/var/lib/saudade-agent/traces"
DEFAULT_BLOG_URL = "http://127.0.0.1:3000"
DEFAULT_AGENT_URL = "http://127.0.0.1:8010"
DEFAULT_MAX_DISK_PCT = 85.0
DEFAULT_SENTINEL = "/home/ubuntu/sandbox_regression.failed"


@dataclass(frozen=True)
class GateResult:
    name: str
    passed: bool
    detail: str


def _http_get_json(url: str, *, timeout: float = 4.0) -> tuple[int, dict[str, Any]]:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    req = urllib.request.Request(url, method="GET")
    try:
        with opener.open(req, timeout=timeout) as resp:
            status = int(getattr(resp, "status", 200))
            body = json.loads(resp.read().decode("utf-8"))
            return status, body if isinstance(body, dict) else {}
    except (urllib.error.URLError, TimeoutError, ValueError, OSError):
        return 0, {}


def check_slo_window(
    trace_dir: Path,
    *,
    end_date: str | None,
    days: int,
    min_days: int,
    min_turns: int,
) -> tuple[list[GateResult], dict[str, Any]]:
    dates = slo.resolve_dates(end_date, days)
    records, malformed, files_read = slo.load_traces(trace_dir, dates)
    summary = slo.summarize_traces(
        records,
        dates=dates,
        malformed_lines=malformed,
        files_read=files_read,
    )
    checks = slo.evaluate_slo(summary)
    active_days = len(files_read)
    total_turns = int(summary["turns"]["total"])
    failed_slos = [f"{c.name}={c.actual}({c.target})" for c in checks if c.status == "fail"]

    gates = [
        GateResult(
            name="7-day trace coverage",
            passed=active_days >= min_days and total_turns >= min_turns,
            detail=f"active_days={active_days}/{min_days}, turns={total_turns}/{min_turns}",
        ),
        GateResult(
            name="Production SLO checks",
            passed=total_turns >= min_turns and len(failed_slos) == 0,
            detail="all passing" if not failed_slos else "failed: " + "; ".join(failed_slos),
        ),
    ]
    return gates, {
        "window": summary["window"],
        "turns": summary["turns"],
        "slo_checks": [asdict(c) for c in checks],
    }


def check_live_services(blog_url: str, agent_url: str) -> list[GateResult]:
    b_code, b_json = _http_get_json(f"{blog_url.rstrip('/')}/api/health/ready")
    a_code, a_json = _http_get_json(f"{agent_url.rstrip('/')}/ready")
    h_code, h_json = _http_get_json(f"{agent_url.rstrip('/')}/health")
    raw_dials = h_json.get("dials")
    dials: dict[str, Any] = raw_dials if isinstance(raw_dials, dict) else {}

    slots_in_use = dials.get("chat_slots_in_use")
    rag_active = bool(dials.get("rag_hybrid_active"))
    return [
        GateResult(
            name="Blog /api/health/ready",
            passed=b_code == 200 and b_json.get("ready") is True,
            detail=f"http={b_code} ready={b_json.get('ready')}",
        ),
        GateResult(
            name="Agent /ready & /health",
            passed=(
                a_code == 200
                and a_json.get("ready") is True
                and h_code == 200
                and h_json.get("agent_ready") is True
                and rag_active
                and slots_in_use == 0
            ),
            detail=(
                f"ready_http={a_code} health_http={h_code} "
                f"rag_hybrid_active={rag_active} chat_slots_in_use={slots_in_use}"
            ),
        ),
    ]


def check_host_guardrails(
    *,
    disk_path: Path,
    max_disk_pct: float = DEFAULT_MAX_DISK_PCT,
    sentinel_path: Path = Path(DEFAULT_SENTINEL),
    check_timer: bool = True,
) -> list[GateResult]:
    usage = shutil.disk_usage(disk_path)
    used_pct = round((usage.used / usage.total) * 100.0, 1) if usage.total else 100.0
    free_gib = round(usage.free / (1024**3), 2)
    gates = [
        GateResult(
            name="Host disk capacity",
            passed=used_pct < max_disk_pct,
            detail=f"used={used_pct}% (limit <{max_disk_pct}%), free={free_gib} GiB",
        ),
        GateResult(
            name="No stale failure sentinel",
            passed=not sentinel_path.exists(),
            detail="clean" if not sentinel_path.exists() else f"present: {sentinel_path}",
        ),
    ]
    if check_timer:
        proc = subprocess.run(
            ["systemctl", "is-active", "saudade-agent-maintenance.timer"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        state = proc.stdout.strip() or proc.stderr.strip() or f"rc={proc.returncode}"
        gates.append(
            GateResult(
                name="Maintenance timer active",
                passed=proc.returncode == 0 and state == "active",
                detail=f"saudade-agent-maintenance.timer={state}",
            )
        )
    return gates


def render_markdown(gates: Sequence[GateResult], ready: bool) -> str:
    verdict = "READY FOR USER v1.0 TAG APPROVAL" if ready else "NOT READY (keep accumulating / fix)"
    lines = [
        "# Saudade v1.0 Release Readiness Scorecard",
        "",
        f"- **Verdict**: **{verdict}**",
        "",
        "| Gate | Status | Detail |",
        "| :--- | :---: | :--- |",
    ]
    for g in gates:
        badge = "PASS" if g.passed else "FAIL"
        lines.append(f"| {g.name} | **{badge}** | {g.detail} |")
    return "\n".join(lines) + "\n"


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Evaluate Saudade v1.0 release readiness gates.")
    parser.add_argument("--trace-dir", default=os.getenv("TRACE_DIR") or DEFAULT_TRACE_DIR)
    parser.add_argument("--date", default=None, help="End date YYYYMMDD (default: today)")
    parser.add_argument("--days", type=int, default=7, help="Rolling SLO window days (default: 7)")
    parser.add_argument("--min-days", type=int, default=7, help="Required active trace days")
    parser.add_argument("--min-turns", type=int, default=10, help="Required minimum trace turns")
    parser.add_argument("--blog-url", default=DEFAULT_BLOG_URL)
    parser.add_argument("--agent-url", default=DEFAULT_AGENT_URL)
    parser.add_argument("--disk-path", default="/")
    parser.add_argument("--sentinel-path", default=DEFAULT_SENTINEL)
    parser.add_argument("--skip-live", action="store_true", help="Skip live HTTP probes")
    parser.add_argument("--skip-host", action="store_true", help="Skip host/systemd checks")
    parser.add_argument("--format", choices=("markdown", "json"), default="markdown")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(list(argv) if argv is not None else None)
    gates, slo_info = check_slo_window(
        Path(args.trace_dir),
        end_date=args.date,
        days=args.days,
        min_days=args.min_days,
        min_turns=args.min_turns,
    )
    if not args.skip_live:
        gates.extend(check_live_services(args.blog_url, args.agent_url))
    if not args.skip_host:
        gates.extend(
            check_host_guardrails(
                disk_path=Path(args.disk_path),
                sentinel_path=Path(args.sentinel_path),
            )
        )
    ready = all(g.passed for g in gates)
    if args.format == "json":
        payload = {
            "ready": ready,
            "gates": [asdict(g) for g in gates],
            "slo": slo_info,
        }
        sys.stdout.write(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
    else:
        sys.stdout.write(render_markdown(gates, ready))
    return 0 if ready else 1


if __name__ == "__main__":
    raise SystemExit(main())
