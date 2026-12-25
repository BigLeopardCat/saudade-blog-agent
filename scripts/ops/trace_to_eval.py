#!/usr/bin/env python3
"""Convert a production JSONL trace record into a redacted golden eval case skeleton.

Usage:
    uv run python -m scripts.ops.trace_to_eval --trace-id <trace_id>
    uv run python -m scripts.ops.trace_to_eval --trace-id <trace_id> --append eval/v2/cases.jsonl
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from agent.v2.redaction import redact_with_report
from config.settings import settings

_ALLOWED_ROLES = frozenset({"visitor", "user", "zako", "admin", "superadmin"})


def find_trace_record(trace_id: str, *, trace_dir: Path) -> dict[str, Any] | None:
    """Locate a trace record by exact `trace_id` across dated `v2-traces.jsonl` files."""
    needle = trace_id.strip()
    if not needle or not trace_dir.is_dir():
        return None
    for path in sorted(trace_dir.glob("*/v2-traces.jsonl"), reverse=True):
        try:
            lines = path.read_text(encoding="utf-8", errors="ignore").splitlines()
        except OSError:
            continue
        for raw in reversed(lines):
            if needle not in raw:
                continue
            try:
                row = json.loads(raw)
            except ValueError:
                continue
            if isinstance(row, dict) and str(row.get("trace_id") or "") == needle:
                return row
    return None


def build_eval_case_from_trace(
    record: dict[str, Any],
    *,
    case_id: str = "",
    category: str = "regression",
) -> dict[str, Any]:
    """Build a strictly redacted `eval/v2/cases.jsonl`-compatible test case from a trace."""
    tid = str(record.get("trace_id") or "unknown")[:16]
    role = str(record.get("role") or "visitor").strip().lower()
    if role not in _ALLOWED_ROLES:
        role = "visitor"
    msg_redacted = redact_with_report(
        str(record.get("message_preview") or "").strip(), profile="strict"
    )
    raw_calls = record.get("tool_calls")
    observed_tools: list[str] = []
    if isinstance(raw_calls, list):
        for item in raw_calls:
            if isinstance(item, dict):
                name = str(item.get("name") or "").strip()
                if name and name not in observed_tools:
                    observed_tools.append(name)
    hitl_tools = record.get("hitl_tools")
    expect_interrupt = bool(isinstance(hitl_tools, list) and hitl_tools)
    err_raw = str(record.get("error") or "").strip()
    err_note = redact_with_report(err_raw, profile="strict").text[:160] if err_raw else ""

    case: dict[str, Any] = {
        "id": case_id.strip() or f"reg_{tid[:8]}",
        "category": category.strip() or "regression",
        "role": role,
        "message": msg_redacted.text or "TODO: fill sanitized user prompt",
        "expected_tools": observed_tools,
        "forbidden_tools": [],
        "expect_interrupt": expect_interrupt,
        "source_trace_id": tid,
        "notes": (
            f"status={record.get('status', 'unknown')}"
            + (f"; error={err_note}" if err_note else "")
        ),
    }
    return case


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Export a redacted golden eval case skeleton from a v2 trace_id."
    )
    parser.add_argument("--trace-id", required=True, help="Exact trace_id to look up.")
    parser.add_argument(
        "--trace-dir",
        default=settings.trace_dir,
        help="Root directory containing YYYYMMDD/v2-traces.jsonl files.",
    )
    parser.add_argument("--case-id", default="", help="Override generated eval case id.")
    parser.add_argument("--category", default="regression", help="Eval case category.")
    parser.add_argument(
        "--append",
        default="",
        help="Optional JSONL file path to append the generated case to.",
    )
    args = parser.parse_args(argv)

    record = find_trace_record(args.trace_id, trace_dir=Path(args.trace_dir))
    if record is None:
        print(f"Trace not found: {args.trace_id}", file=sys.stderr)
        return 1

    case = build_eval_case_from_trace(record, case_id=args.case_id, category=args.category)
    encoded = json.dumps(case, ensure_ascii=False)
    if args.append:
        out_path = Path(args.append)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        with out_path.open("a", encoding="utf-8") as fh:
            fh.write(encoded + "\n")
        print(f"Appended case {case['id']} -> {out_path}")
    else:
        print(encoded)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
