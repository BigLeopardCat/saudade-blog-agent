#!/usr/bin/env python3
"""Daily maintenance runner: archive 7-day v2 SLO digest and enforce trace retention.

Dry-run by default (reads traces and prints plan without mutating disk).
Pass ``--apply`` to write digest files under ``{REPORT_DIR}`` and remove expired
trace files and empty expired date directories under ``{TRACE_DIR}``.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

_OPS_DIR = Path(__file__).resolve().parent
if str(_OPS_DIR) not in sys.path:
    sys.path.insert(0, str(_OPS_DIR))

import trace_slo_report as slo  # noqa: E402

_SHANGHAI = ZoneInfo("Asia/Shanghai")
DEFAULT_TRACE_DIR = "/var/lib/saudade-agent/traces"
DEFAULT_REPORT_DIR = "/var/lib/saudade-agent/reports/slo"
DEFAULT_DIGEST_DAYS = 7
DEFAULT_KEEP_TRACE_DAYS = 30
DEFAULT_KEEP_REPORT_DAYS = 90

_DATE_DIR_RE = re.compile(r"^\d{8}$")
_REPORT_FILE_RE = re.compile(r"^slo-(\d{8})\.(md|json)$")
_TRACE_SUFFIXES = (".json", ".json.gz", ".json.tmp", ".jsonl", ".jsonl.gz", ".jsonl.tmp")


@dataclass(frozen=True)
class RetentionPlan:
    """Read-only trace cleanup plan shared between dry-run and ``--apply``."""

    trace_dir: str
    cutoff_date: str
    keep_days: int
    expired_dirs: list[Path]
    files_to_delete: list[Path]
    bytes_to_free: int
    skipped_entries: list[str]


@dataclass(frozen=True)
class RetentionResult:
    """Observed filesystem mutations performed during ``--apply``."""

    files_deleted: int
    dirs_removed: int
    bytes_freed: int
    errors: list[str]


def _parse_ymd(value: str) -> date | None:
    if not _DATE_DIR_RE.fullmatch(value):
        return None
    try:
        return datetime.strptime(value, "%Y%m%d").date()
    except ValueError:
        return None


def _is_trace_artifact(path: Path) -> bool:
    if path.is_symlink() or not path.is_file():
        return False
    name = path.name
    if name.endswith(_TRACE_SUFFIXES):
        return True
    return ".json." in name and name.endswith(".gz")


def _scan_expired_dir(
    day_dir: Path,
    files_to_delete: list[Path],
    skipped_entries: list[str],
) -> int:
    total_bytes = 0
    for child in sorted(day_dir.iterdir(), key=lambda p: p.name):
        if _is_trace_artifact(child):
            try:
                total_bytes += child.stat().st_size
            except OSError:
                skipped_entries.append(f"stat_failed:{child}")
                continue
            files_to_delete.append(child)
        else:
            skipped_entries.append(f"non_trace:{child}")
    return total_bytes


def plan_trace_retention(
    trace_dir: Path,
    *,
    anchor_day: str,
    keep_days: int = DEFAULT_KEEP_TRACE_DAYS,
) -> RetentionPlan:
    """Identify expired ``YYYYMMDD`` trace directories strictly older than ``keep_days``."""
    if keep_days < 1:
        raise ValueError("--keep-days must be >= 1")
    anchor = _parse_ymd(anchor_day)
    if anchor is None:
        raise ValueError(f"invalid YYYYMMDD anchor date: {anchor_day!r}")
    cutoff = anchor - timedelta(days=keep_days)

    expired_dirs: list[Path] = []
    files_to_delete: list[Path] = []
    skipped_entries: list[str] = []
    bytes_to_free = 0

    if trace_dir.is_dir():
        for entry in sorted(trace_dir.iterdir(), key=lambda p: p.name):
            if entry.is_symlink() or not entry.is_dir():
                continue
            day_date = _parse_ymd(entry.name)
            if day_date is None or day_date >= cutoff:
                continue
            expired_dirs.append(entry)
            bytes_to_free += _scan_expired_dir(entry, files_to_delete, skipped_entries)

    return RetentionPlan(
        trace_dir=str(trace_dir),
        cutoff_date=cutoff.strftime("%Y%m%d"),
        keep_days=keep_days,
        expired_dirs=expired_dirs,
        files_to_delete=files_to_delete,
        bytes_to_free=bytes_to_free,
        skipped_entries=skipped_entries,
    )


def apply_trace_retention(plan: RetentionPlan) -> RetentionResult:
    """Execute a pre-computed trace retention plan without touching non-trace files."""
    files_deleted = 0
    dirs_removed = 0
    bytes_freed = 0
    errors: list[str] = []

    for path in plan.files_to_delete:
        try:
            size = path.stat().st_size
            path.unlink()
            files_deleted += 1
            bytes_freed += size
        except FileNotFoundError:
            continue
        except OSError as exc:
            errors.append(f"unlink {path}: {exc}")

    for day_dir in plan.expired_dirs:
        try:
            if day_dir.is_dir() and not any(day_dir.iterdir()):
                day_dir.rmdir()
                dirs_removed += 1
        except OSError as exc:
            errors.append(f"rmdir {day_dir}: {exc}")

    return RetentionResult(
        files_deleted=files_deleted,
        dirs_removed=dirs_removed,
        bytes_freed=bytes_freed,
        errors=errors,
    )


def _atomic_write_text(target: Path, content: str) -> None:
    tmp = target.with_name(target.name + ".tmp")
    tmp.write_text(content, encoding="utf-8")
    os.replace(tmp, target)


def prune_old_reports(
    report_dir: Path,
    *,
    anchor_day: str,
    keep_days: int = DEFAULT_KEEP_REPORT_DAYS,
) -> int:
    """Remove archived ``slo-YYYYMMDD.{md,json}`` files older than ``keep_days``."""
    if keep_days < 1 or not report_dir.is_dir():
        return 0
    anchor = _parse_ymd(anchor_day)
    if anchor is None:
        return 0
    cutoff = anchor - timedelta(days=keep_days)
    removed = 0
    for entry in sorted(report_dir.iterdir(), key=lambda p: p.name):
        if entry.is_symlink() or not entry.is_file():
            continue
        match = _REPORT_FILE_RE.fullmatch(entry.name)
        if not match:
            continue
        day_date = _parse_ymd(match.group(1))
        if day_date is not None and day_date < cutoff:
            try:
                entry.unlink()
                removed += 1
            except OSError:
                continue
    return removed


def _classify_slo_status(
    summary: dict[str, Any],
    checks: Sequence[slo.SloCheckResult],
) -> str:
    if summary["turns"]["total"] == 0:
        return "NO_DATA"
    if any(item.status == "fail" for item in checks):
        return "WARN"
    return "PASS"


def _archive_digest(
    report_dir: Path,
    *,
    anchor_day: str,
    markdown_text: str,
    json_payload: dict[str, Any],
    keep_reports_days: int,
) -> tuple[list[str], int, list[str]]:
    written: list[str] = []
    errors: list[str] = []
    pruned = 0
    try:
        report_dir.mkdir(parents=True, exist_ok=True)
        md_file = report_dir / f"slo-{anchor_day}.md"
        json_file = report_dir / f"slo-{anchor_day}.json"
        latest_md = report_dir / "latest.md"
        latest_json = report_dir / "latest.json"
        json_text = json.dumps(json_payload, ensure_ascii=False, indent=2) + "\n"
        _atomic_write_text(md_file, markdown_text)
        _atomic_write_text(json_file, json_text)
        _atomic_write_text(latest_md, markdown_text)
        _atomic_write_text(latest_json, json_text)
        written = [str(md_file), str(json_file), str(latest_md), str(latest_json)]
        pruned = prune_old_reports(report_dir, anchor_day=anchor_day, keep_days=keep_reports_days)
    except OSError as exc:
        errors.append(f"write digest under {report_dir}: {exc}")
    return written, pruned, errors


def run_maintenance(
    *,
    trace_dir: Path,
    report_dir: Path,
    anchor_day: str,
    digest_days: int = DEFAULT_DIGEST_DAYS,
    keep_days: int = DEFAULT_KEEP_TRACE_DAYS,
    keep_reports_days: int = DEFAULT_KEEP_REPORT_DAYS,
    apply: bool = False,
) -> tuple[dict[str, Any], str, int]:
    """Generate SLO digest and run trace retention; return (payload, text_digest, exit_code)."""
    dates = slo.resolve_dates(anchor_day, digest_days)
    records, malformed, files_read = slo.load_traces(trace_dir, dates)
    summary = slo.summarize_traces(
        records,
        dates=dates,
        malformed_lines=malformed,
        files_read=files_read,
    )
    checks = slo.evaluate_slo(summary)
    slo_status = _classify_slo_status(summary, checks)
    markdown_text = slo.render_markdown(summary, checks)
    text_digest = slo.render_text(summary, checks)

    plan = plan_trace_retention(trace_dir, anchor_day=anchor_day, keep_days=keep_days)
    errors: list[str] = []
    written_reports: list[str] = []
    pruned_reports = 0
    applied_retention: RetentionResult | None = None

    digest_payload = {
        "generated_at": datetime.now(_SHANGHAI).isoformat(timespec="seconds"),
        "anchor_date": anchor_day,
        "slo_status": slo_status,
        "summary": summary,
        "slo_checks": [asdict(c) for c in checks],
    }

    if apply:
        written_reports, pruned_reports, report_errors = _archive_digest(
            report_dir,
            anchor_day=anchor_day,
            markdown_text=markdown_text,
            json_payload=digest_payload,
            keep_reports_days=keep_reports_days,
        )
        errors.extend(report_errors)
        applied_retention = apply_trace_retention(plan)
        errors.extend(applied_retention.errors)

    payload: dict[str, Any] = {
        "mode": "apply" if apply else "dry-run",
        "anchor_date": anchor_day,
        "slo_status": slo_status,
        "digest": {
            "days": digest_days,
            "report_dir": str(report_dir),
            "written_files": written_reports,
            "pruned_reports": pruned_reports,
            "turns": summary["turns"]["total"],
        },
        "retention": {
            "trace_dir": plan.trace_dir,
            "cutoff_date": plan.cutoff_date,
            "keep_days": plan.keep_days,
            "expired_dirs": len(plan.expired_dirs),
            "files_to_delete": len(plan.files_to_delete),
            "bytes_to_free": plan.bytes_to_free,
            "skipped_entries": len(plan.skipped_entries),
            "applied": asdict(applied_retention) if applied_retention is not None else None,
        },
        "errors": errors,
    }
    return payload, text_digest, (1 if errors else 0)


def _format_human(payload: dict[str, Any], text_digest: str) -> str:
    ret = payload["retention"]
    dig = payload["digest"]
    header = (
        f"=== Saudade Agent Daily Maintenance "
        f"({payload['mode']}, date={payload['anchor_date']}) ==="
    )
    lines = [
        header,
        f"SLO_STATUS={payload['slo_status']} digest_days={dig['days']} turns={dig['turns']}",
        text_digest.rstrip(),
        (
            f"Retention: cutoff<{ret['cutoff_date']} (keep={ret['keep_days']}d) "
            f"expired_dirs={ret['expired_dirs']} files={ret['files_to_delete']} "
            f"bytes={ret['bytes_to_free']} skipped={ret['skipped_entries']}"
        ),
    ]
    applied = ret["applied"]
    if applied is not None:
        lines.append(
            f"Applied: files_deleted={applied['files_deleted']} "
            f"dirs_removed={applied['dirs_removed']} bytes_freed={applied['bytes_freed']} "
            f"reports_written={len(dig['written_files'])} reports_pruned={dig['pruned_reports']}"
        )
    if payload["errors"]:
        lines.append(f"Errors: {payload['errors']}")
    return "\n".join(lines) + "\n"


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Archive 7-day v2 SLO digest and clean expired trace directories."
    )
    parser.add_argument(
        "--trace-dir",
        default=os.getenv("TRACE_DIR") or DEFAULT_TRACE_DIR,
        help="Root directory containing {YYYYMMDD}/ trace subdirectories",
    )
    parser.add_argument(
        "--report-dir",
        default=os.getenv("SLO_REPORT_DIR") or DEFAULT_REPORT_DIR,
        help="Output directory for archived SLO Markdown/JSON digests",
    )
    parser.add_argument(
        "--date",
        default=None,
        help="Anchor date in YYYYMMDD (Asia/Shanghai, default: today)",
    )
    parser.add_argument(
        "--digest-days",
        type=int,
        default=DEFAULT_DIGEST_DAYS,
        help="Rolling window in days for the SLO digest (default: 7)",
    )
    parser.add_argument(
        "--keep-days",
        type=int,
        default=DEFAULT_KEEP_TRACE_DAYS,
        help="Retain trace directories from the last N days (default: 30)",
    )
    parser.add_argument(
        "--keep-reports-days",
        type=int,
        default=DEFAULT_KEEP_REPORT_DAYS,
        help="Retain archived SLO reports from the last N days (default: 90)",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Write digest files and delete expired traces (omit for dry-run)",
    )
    parser.add_argument("--json", action="store_true", help="Emit machine-readable JSON summary")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point."""
    args = _build_parser().parse_args(list(argv) if argv is not None else None)
    anchor_day = args.date or datetime.now(_SHANGHAI).strftime("%Y%m%d")
    payload, text_digest, rc = run_maintenance(
        trace_dir=Path(args.trace_dir),
        report_dir=Path(args.report_dir),
        anchor_day=anchor_day,
        digest_days=args.digest_days,
        keep_days=args.keep_days,
        keep_reports_days=args.keep_reports_days,
        apply=args.apply,
    )
    if args.json:
        sys.stdout.write(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
    else:
        sys.stdout.write(_format_human(payload, text_digest))
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
