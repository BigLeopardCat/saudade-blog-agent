#!/usr/bin/env python3
"""Harvest recurring zero-hit / low-confidence RAG queries into golden eval candidates.

Reads `{trace_dir}/rag_misses.jsonl`, deduplicates normalized queries, ranks top
knowledge blind spots, exports candidate JSONL cases compatible with
`eval/v2/rag_cases.jsonl`, and optionally pushes them to a Langfuse dataset.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Iterable, Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))


@dataclass
class MissCluster:
    normalized_query: str
    sample_query: str
    count: int = 0
    zero_hit_count: int = 0
    low_confidence_count: int = 0
    max_top_score: float | None = None
    min_top_score: float | None = None
    modes: list[str] = field(default_factory=list)
    first_seen: str = ""
    last_seen: str = ""


def _normalize_query(query: str) -> str:
    return " ".join(query.strip().lower().split())


def load_miss_records(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    rows: list[dict[str, Any]] = []
    for raw_line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict) and isinstance(obj.get("query"), str):
            rows.append(obj)
    return rows


def harvest_misses(
    records: Iterable[dict[str, Any]],
    *,
    min_count: int = 1,
    limit: int = 30,
) -> list[MissCluster]:
    clusters: dict[str, MissCluster] = {}
    for row in records:
        sample = " ".join(str(row.get("query") or "").split()).strip()
        if not sample:
            continue
        key = _normalize_query(sample)
        cluster = clusters.get(key)
        if cluster is None:
            cluster = MissCluster(normalized_query=key, sample_query=sample)
            clusters[key] = cluster
        cluster.count += 1
        reason = str(row.get("reason") or "")
        if reason == "zero_hit":
            cluster.zero_hit_count += 1
        elif reason == "low_confidence":
            cluster.low_confidence_count += 1

        score = row.get("top_score")
        if isinstance(score, int | float) and not isinstance(score, bool):
            fscore = round(float(score), 4)
            if cluster.max_top_score is None or fscore > cluster.max_top_score:
                cluster.max_top_score = fscore
            if cluster.min_top_score is None or fscore < cluster.min_top_score:
                cluster.min_top_score = fscore

        mode = str(row.get("mode") or "").strip()
        if mode and mode not in cluster.modes:
            cluster.modes.append(mode)

        ts = str(row.get("ts") or "").strip()
        if ts:
            if not cluster.first_seen or ts < cluster.first_seen:
                cluster.first_seen = ts
            if not cluster.last_seen or ts > cluster.last_seen:
                cluster.last_seen = ts

    ranked = [c for c in clusters.values() if c.count >= max(1, min_count)]
    ranked.sort(key=lambda c: (-c.count, -c.zero_hit_count, c.last_seen), reverse=False)
    # Sort descending by count, descending by zero_hit_count, descending by last_seen
    ranked.sort(key=lambda c: (c.count, c.zero_hit_count, c.last_seen), reverse=True)
    return ranked[: max(1, limit)]


def build_candidate_cases(
    clusters: Sequence[MissCluster],
    *,
    id_prefix: str = "miss",
) -> list[dict[str, Any]]:
    return [
        {
            "id": f"{id_prefix}_{idx:02d}",
            "type": "harvested_miss",
            "query": c.sample_query,
            "expected_ids": [],
            "meta": {
                "count": c.count,
                "zero_hit": c.zero_hit_count,
                "low_confidence": c.low_confidence_count,
                "max_top_score": c.max_top_score,
                "last_seen": c.last_seen,
            },
        }
        for idx, c in enumerate(clusters, start=1)
    ]


def render_harvest_markdown(clusters: Sequence[MissCluster], *, total_records: int) -> str:
    lines = [
        "# RAG Miss-Loop 盲区收割报告",
        "",
        f"- 原始 miss 记录数：{total_records}",
        f"- 去重后高频盲区簇：{len(clusters)}",
        "",
        "| 排名 | 频次 | 零命中 / 低置信 | 最高分 | 最近出现 | 查询样本 |",
        "|---:|---:|---:|---:|---|---|",
    ]
    for idx, c in enumerate(clusters, start=1):
        score_txt = f"{c.max_top_score:.3f}" if c.max_top_score is not None else "-"
        safe_q = c.sample_query.replace("|", "\\|")
        lines.append(
            f"| {idx} | {c.count} | {c.zero_hit_count} / {c.low_confidence_count} | "
            f"{score_txt} | `{c.last_seen or '-'}` | {safe_q} |"
        )
    lines.append("")
    return "\n".join(lines)


def push_clusters_to_langfuse(
    clusters: Sequence[MissCluster],
    *,
    dataset_name: str = "rag-miss-loop",
    client: Any = None,
) -> int:
    """Optionally push harvested miss clusters to a Langfuse dataset."""
    if not clusters:
        return 0
    if client is None:
        if not (os.getenv("LANGFUSE_PUBLIC_KEY") and os.getenv("LANGFUSE_SECRET_KEY")):
            return 0
        try:
            from langfuse import Langfuse

            client = Langfuse()
        except Exception:  # noqa: BLE001
            return 0
    try:
        client.create_dataset(name=dataset_name)
    except Exception:  # noqa: BLE001
        pass
    pushed = 0
    for c in clusters:
        client.create_dataset_item(
            dataset_name=dataset_name,
            input={"query": c.sample_query},
            metadata={
                "count": c.count,
                "zero_hit_count": c.zero_hit_count,
                "low_confidence_count": c.low_confidence_count,
                "max_top_score": c.max_top_score,
                "modes": c.modes,
                "last_seen": c.last_seen,
            },
        )
        pushed += 1
    if hasattr(client, "flush"):
        client.flush()
    return pushed


def _resolve_default_input() -> Path:
    from config.settings import settings

    return Path(settings.trace_dir) / "rag_misses.jsonl"


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Harvest rag_misses.jsonl into eval candidates.")
    parser.add_argument("--input", type=Path, default=None, help="Path to rag_misses.jsonl")
    parser.add_argument("--min-count", type=int, default=1)
    parser.add_argument("--limit", type=int, default=30)
    parser.add_argument("--report-json", type=Path, default=None)
    parser.add_argument("--report-md", type=Path, default=None)
    parser.add_argument(
        "--export-cases",
        type=Path,
        default=None,
        help="Write candidate eval JSONL cases (compatible with eval/v2/rag_cases.jsonl).",
    )
    parser.add_argument(
        "--push-langfuse",
        action="store_true",
        help="Push harvested blind spots to a Langfuse dataset if credentials are configured.",
    )
    parser.add_argument("--langfuse-dataset", type=str, default="rag-miss-loop")
    args = parser.parse_args(list(argv) if argv is not None else None)

    src = args.input or _resolve_default_input()
    records = load_miss_records(src)
    clusters = harvest_misses(records, min_count=args.min_count, limit=args.limit)
    summary = {
        "source": str(src),
        "total_records": len(records),
        "clusters": [asdict(c) for c in clusters],
    }
    if args.push_langfuse:
        summary["langfuse_pushed"] = push_clusters_to_langfuse(
            clusters, dataset_name=args.langfuse_dataset
        )
    if args.report_json:
        args.report_json.parent.mkdir(parents=True, exist_ok=True)
        args.report_json.write_text(
            json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    if args.report_md:
        args.report_md.parent.mkdir(parents=True, exist_ok=True)
        args.report_md.write_text(
            render_harvest_markdown(clusters, total_records=len(records)),
            encoding="utf-8",
        )
    if args.export_cases:
        args.export_cases.parent.mkdir(parents=True, exist_ok=True)
        lines = [
            json.dumps(case, ensure_ascii=False)
            for case in build_candidate_cases(clusters)
        ]
        args.export_cases.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
