"""Single-track RAG retrieval & ablation evaluation harness for Saudade Agent v2.

Evaluates the live/loaded `RagIndex` across 4 retrieval configurations on the exact
same corpus snapshot:
  - bm25:         pure lexical BM25 + domain synonym expansion
  - vector:       pure pgvector dense similarity (bge-small-zh-v1.5-q8_0)
  - hybrid:       BM25 + pgvector RRF fusion (raw)
  - hybrid_gated: production v2 path (Hybrid RRF + calibrated relevance floor)

Metrics: HitRate@1, HitRate@3, Recall@5, MRR@10, NDCG@5, Negative Rejection Rate,
and P50 / P95 retrieval latency (ms).
"""

from __future__ import annotations

import argparse
import json
import math
import statistics
import time
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from agent.v2.persistence import _extract_hit_evidence, passes_relevance_gate

DEFAULT_RAG_CASES_PATH = Path(__file__).with_name("rag_cases.jsonl")


@dataclass(frozen=True)
class RagEvalCase:
    id: str
    type: str
    query: str
    expected_ids: tuple[int, ...]


@dataclass
class CaseRetrievalMetrics:
    id: str
    type: str
    query: str
    expected_ids: list[int]
    returned_ids: list[int]
    hit1: float
    hit3: float
    recall5: float
    mrr10: float
    ndcg5: float
    rejected_negative: bool | None
    latency_ms: float


@dataclass
class ModeSummary:
    mode: str
    positive_cases: int
    negative_cases: int
    hit_rate_1: float
    hit_rate_3: float
    recall_5: float
    mrr_10: float
    ndcg_5: float
    negative_rejection_rate: float
    p50_latency_ms: float
    p95_latency_ms: float
    misses: list[dict[str, Any]] = field(default_factory=list)


def load_rag_cases(path: Path = DEFAULT_RAG_CASES_PATH) -> list[RagEvalCase]:
    cases: list[RagEvalCase] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        cleaned = line.strip()
        if not cleaned:
            continue
        raw = json.loads(cleaned)
        cases.append(
            RagEvalCase(
                id=str(raw["id"]),
                type=str(raw["type"]),
                query=str(raw["query"]),
                expected_ids=tuple(int(x) for x in raw.get("expected_ids", [])),
            )
        )
    return cases


def _ndcg_at_k(returned: Sequence[int], relevant: set[int], k: int = 5) -> float:
    if not relevant:
        return 0.0
    dcg = 0.0
    for idx, doc_id in enumerate(returned[:k], start=1):
        if doc_id in relevant:
            dcg += 1.0 / math.log2(idx + 1)
    ideal_hits = min(len(relevant), k)
    idcg = sum(1.0 / math.log2(idx + 1) for idx in range(1, ideal_hits + 1))
    return dcg / idcg if idcg > 0 else 0.0


def _score_case(
    case: RagEvalCase,
    returned_ids: list[int],
    latency_ms: float,
) -> CaseRetrievalMetrics:
    relevant = set(case.expected_ids)
    if not relevant:
        return CaseRetrievalMetrics(
            id=case.id,
            type=case.type,
            query=case.query,
            expected_ids=[],
            returned_ids=returned_ids,
            hit1=0.0,
            hit3=0.0,
            recall5=0.0,
            mrr10=0.0,
            ndcg5=0.0,
            rejected_negative=len(returned_ids) == 0,
            latency_ms=round(latency_ms, 2),
        )

    top1 = returned_ids[:1]
    top3 = returned_ids[:3]
    top5 = returned_ids[:5]
    top10 = returned_ids[:10]
    rr = 0.0
    for rank, doc_id in enumerate(top10, start=1):
        if doc_id in relevant:
            rr = 1.0 / rank
            break
    return CaseRetrievalMetrics(
        id=case.id,
        type=case.type,
        query=case.query,
        expected_ids=list(case.expected_ids),
        returned_ids=returned_ids,
        hit1=1.0 if any(x in relevant for x in top1) else 0.0,
        hit3=1.0 if any(x in relevant for x in top3) else 0.0,
        recall5=len(relevant.intersection(top5)) / len(relevant),
        mrr10=rr,
        ndcg5=_ndcg_at_k(returned_ids, relevant, k=5),
        rejected_negative=None,
        latency_ms=round(latency_ms, 2),
    )


def _percentile(values: Sequence[float], p: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, int(round((len(ordered) - 1) * p))))
    return round(ordered[idx], 2)


def evaluate_retriever(
    mode: str,
    cases: Sequence[RagEvalCase],
    search_fn: Callable[[str, int], list[int]],
    *,
    top_k: int = 10,
) -> ModeSummary:
    outcomes: list[CaseRetrievalMetrics] = []
    for case in cases:
        t0 = time.perf_counter()
        ids = search_fn(case.query, top_k)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        outcomes.append(_score_case(case, ids, elapsed_ms))

    pos = [o for o in outcomes if o.expected_ids]
    neg = [o for o in outcomes if not o.expected_ids]
    latencies = [o.latency_ms for o in outcomes]
    misses = [
        {"id": o.id, "type": o.type, "expected": o.expected_ids, "got": o.returned_ids[:5]}
        for o in outcomes
        if (o.expected_ids and o.hit3 < 1.0) or (not o.expected_ids and not o.rejected_negative)
    ]
    return ModeSummary(
        mode=mode,
        positive_cases=len(pos),
        negative_cases=len(neg),
        hit_rate_1=round(statistics.fmean(o.hit1 for o in pos) * 100, 1) if pos else 0.0,
        hit_rate_3=round(statistics.fmean(o.hit3 for o in pos) * 100, 1) if pos else 0.0,
        recall_5=round(statistics.fmean(o.recall5 for o in pos) * 100, 1) if pos else 0.0,
        mrr_10=round(statistics.fmean(o.mrr10 for o in pos), 4) if pos else 0.0,
        ndcg_5=round(statistics.fmean(o.ndcg5 for o in pos), 4) if pos else 0.0,
        negative_rejection_rate=(
            round(statistics.fmean(1.0 if o.rejected_negative else 0.0 for o in neg) * 100, 1)
            if neg
            else 100.0
        ),
        p50_latency_ms=_percentile(latencies, 0.50),
        p95_latency_ms=_percentile(latencies, 0.95),
        misses=misses,
    )


def _passes_custom_gate(
    scores: dict[str, float],
    *,
    min_bm25: float,
    min_vector: float,
    min_hybrid_vec: float = 0.42,
) -> bool:
    bm25 = scores.get("bm25")
    vec = scores.get("vector")
    if vec is not None:
        if vec >= min_vector:
            return True
        return bm25 is not None and bm25 >= min_bm25 and vec >= min_hybrid_vec
    if bm25 is not None:
        return bm25 >= 2.0
    return True


def _extract_ids(
    rows: Sequence[dict[str, Any]] | None,
    *,
    gated: bool = False,
    min_bm25: float | None = None,
    min_vector: float | None = None,
) -> list[int]:
    ids: list[int] = []
    for row in rows or ():
        aid = row.get("id")
        if not isinstance(aid, int) or aid <= 0:
            continue
        if gated:
            _, _, scores = _extract_hit_evidence(row)
            if min_bm25 is None and min_vector is None:
                if not passes_relevance_gate(scores):
                    continue
            elif not _passes_custom_gate(
                scores,
                min_bm25=4.5 if min_bm25 is None else min_bm25,
                min_vector=0.53 if min_vector is None else min_vector,
            ):
                continue
        ids.append(aid)
    return ids


DEFAULT_GATE_SWEEP: tuple[tuple[float, float], ...] = (
    (0.0, 0.0),
    (3.5, 0.48),
    (4.0, 0.50),
    (4.5, 0.53),
    (5.0, 0.56),
    (5.5, 0.60),
)


def run_gate_sweep(
    cases: Sequence[RagEvalCase],
    *,
    grid: Sequence[tuple[float, float]] = DEFAULT_GATE_SWEEP,
    top_k: int = 10,
) -> list[ModeSummary]:
    """Sweep dual-signal `(min_bm25, min_vector)` floors to chart Recall vs Rejection."""
    from rag import search as rag_search

    idx = rag_search.get_index()
    idx.build()
    cached_rows = {case.query: idx.search(case.query, top_k) for case in cases}
    results: list[ModeSummary] = []
    for min_bm25, min_vec in grid:
        label = (
            "raw_hybrid (no gate)"
            if min_bm25 == 0.0 and min_vec == 0.0
            else f"gate (vec>={min_vec:.2f} | bm25>={min_bm25:.1f}&vec>=0.42)"
        )
        results.append(
            evaluate_retriever(
                label,
                cases,
                lambda q, _k, mb=min_bm25, mv=min_vec: _extract_ids(  # type: ignore[misc]
                    cached_rows[q],
                    gated=not (mb == 0.0 and mv == 0.0),
                    min_bm25=mb,
                    min_vector=mv,
                ),
                top_k=top_k,
            )
        )
    return results


def run_ablation(cases: Sequence[RagEvalCase], *, top_k: int = 10) -> list[ModeSummary]:
    from rag import search as rag_search

    idx = rag_search.get_index()
    idx.build()
    retrievers: list[tuple[str, Callable[[str, int], list[int]]]] = [
        ("bm25", lambda q, k: _extract_ids(idx._lexical_ranked(q, k))),
        ("vector", lambda q, k: _extract_ids(idx._vector_ranked(q, k)[0])),
        ("hybrid", lambda q, k: _extract_ids(idx.search(q, k))),
        ("hybrid_gated", lambda q, k: _extract_ids(idx.search(q, k), gated=True)),
    ]
    return [evaluate_retriever(mode, cases, fn, top_k=top_k) for mode, fn in retrievers]


def render_markdown(summaries: Sequence[ModeSummary]) -> str:
    lines = [
        "# Saudade Agent v2 单轨 RAG 检索消融评测报告",
        "",
        (
            "| 检索模式 | Hit@1 | Hit@3 | Recall@5 | MRR@10 | NDCG@5 | "
            "负样本拒答率 | P50 (ms) | P95 (ms) |"
        ),
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for s in summaries:
        lines.append(
            f"| `{s.mode}` | {s.hit_rate_1:.1f}% | {s.hit_rate_3:.1f}% | "
            f"{s.recall_5:.1f}% | {s.mrr_10:.4f} | {s.ndcg_5:.4f} | "
            f"{s.negative_rejection_rate:.1f}% | {s.p50_latency_ms:.1f} | {s.p95_latency_ms:.1f} |"
        )
    return "\n".join(lines) + "\n"


def main() -> None:
    parser = argparse.ArgumentParser(description="Run v2 single-track RAG retrieval ablation eval.")
    parser.add_argument("--cases", type=Path, default=DEFAULT_RAG_CASES_PATH)
    parser.add_argument("--top-k", type=int, default=10)
    parser.add_argument(
        "--sweep", action="store_true", help="Run dual-signal gate threshold sweep."
    )
    parser.add_argument("--report-json", type=Path, default=None)
    parser.add_argument("--report-md", type=Path, default=None)
    args = parser.parse_args()

    cases = load_rag_cases(args.cases)
    summaries = (
        run_gate_sweep(cases, top_k=args.top_k)
        if args.sweep
        else run_ablation(cases, top_k=args.top_k)
    )
    payload = [asdict(s) for s in summaries]
    if args.report_json:
        args.report_json.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    if args.report_md:
        args.report_md.write_text(render_markdown(summaries), encoding="utf-8")
    print(json.dumps(payload, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
