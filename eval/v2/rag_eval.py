"""Single-track PostgreSQL `article_chunk` RAG ablation & Pareto gate sweep harness.

Evaluates the live `PostgresChunkStore` across 4 retrieval configurations on the exact
same PostgreSQL `article_chunk` snapshot:
  - lexical:      pure PostgreSQL `tsvector` (`jieba` + English stemming + title/heading boost)
  - vector:       pure `pgvector` dense cosine similarity (`bge-small-zh-v1.5-q8_0`)
  - hybrid:       title-weighted lexical + `pgvector` RRF fusion (raw)
  - hybrid_gated: production v2 path (Hybrid RRF + Pareto-calibrated dual-signal gate)

Metrics: HitRate@1, HitRate@3, Recall@5, MRR@10, NDCG@5, Negative Rejection Rate,
and P50 / P95 retrieval latency (ms).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import statistics
import time
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from agent.v2.persistence import passes_relevance_gate
from agent.v2.rag.store import ChunkHit, PostgresChunkStore
from agent.v2.rag.worker import embed_texts_openai_compatible
from config.settings import settings

DEFAULT_RAG_CASES_PATH = Path(__file__).with_name("rag_cases.jsonl")

DEFAULT_GATE_SWEEP: tuple[tuple[float, float, float], ...] = (
    (0.0, 0.0, 0.0),
    (0.58, 0.60, 0.48),
    (0.60, 0.60, 0.50),
    (0.62, 0.80, 0.52),
    (0.64, 0.90, 0.54),
    (0.66, 1.00, 0.56),
    (0.68, 1.10, 0.58),
    (0.70, 1.20, 0.60),
)


@dataclass(frozen=True)
class RagEvalCase:
    id: str
    type: str
    query: str
    expected_ids: tuple[int, ...]
    verified_at: str = ""


@dataclass(frozen=True)
class IndexedArticleMeta:
    article_id: int
    title: str
    chunks: int
    version: int
    updated_at: str


@dataclass
class CorpusDriftReport:
    total_cases: int
    indexed_articles: int
    missing_expected: list[dict[str, Any]] = field(default_factory=list)
    stale_positives: list[dict[str, Any]] = field(default_factory=list)
    drifted_negatives: list[dict[str, Any]] = field(default_factory=list)
    uncovered_articles: list[dict[str, Any]] = field(default_factory=list)

    @property
    def has_drift(self) -> bool:
        return bool(self.missing_expected or self.stale_positives or self.drifted_negatives)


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
                verified_at=str(raw.get("verified_at") or ""),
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


def _summarize(mode: str, outcomes: Sequence[CaseRetrievalMetrics]) -> ModeSummary:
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
    return _summarize(mode, outcomes)


def _passes_custom_gate(
    hit: ChunkHit,
    *,
    min_vec: float,
    min_lex: float,
    hybrid_vec: float,
) -> bool:
    if min_vec <= 0.0 and min_lex <= 0.0:
        return True
    if hit.vector_score is not None:
        if hit.vector_score >= min_vec:
            return True
        return (
            hit.lexical_score is not None
            and hit.lexical_score >= min_lex
            and hit.vector_score >= hybrid_vec
        )
    if hit.lexical_score is not None:
        return hit.lexical_score >= min_lex
    return True


def _extract_hit_ids(
    hits: Sequence[ChunkHit],
    *,
    gated: bool = False,
    custom_gate: tuple[float, float, float] | None = None,
) -> list[int]:
    ids: list[int] = []
    for hit in hits:
        if custom_gate is not None:
            mv, ml, hv = custom_gate
            if not _passes_custom_gate(hit, min_vec=mv, min_lex=ml, hybrid_vec=hv):
                continue
        elif gated:
            scores = hit.to_semantic_hit().get("scores")
            if not passes_relevance_gate(scores):
                continue
        ids.append(hit.article_id)
    return ids


async def _collect_pg_runs(
    cases: Sequence[RagEvalCase],
    *,
    top_k: int,
    modes: Sequence[str],
) -> dict[str, list[tuple[RagEvalCase, list[ChunkHit], float]]]:
    from psycopg import AsyncConnection
    from psycopg.rows import DictRow, dict_row
    from psycopg_pool import AsyncConnectionPool

    dsn = settings.checkpoint_dsn.strip()
    if not dsn:
        raise RuntimeError("CHECKPOINT_DSN must be configured to run live PostgreSQL RAG eval")

    pool: AsyncConnectionPool[AsyncConnection[DictRow]] = AsyncConnectionPool(
        conninfo=dsn,
        connection_class=AsyncConnection[DictRow],
        min_size=1,
        max_size=4,
        kwargs={"autocommit": True, "prepare_threshold": 0, "row_factory": dict_row},
        open=False,
    )
    results: dict[str, list[tuple[RagEvalCase, list[ChunkHit], float]]] = {m: [] for m in modes}
    async with pool:
        await pool.open(wait=True, timeout=10.0)
        store = PostgresChunkStore(pool)
        for case in cases:
            t_emb = time.perf_counter()
            vecs = await embed_texts_openai_compatible([case.query], input_kind="query")
            emb_ms = (time.perf_counter() - t_emb) * 1000.0
            qvec = vecs[0] if vecs else None
            for mode in modes:
                t0 = time.perf_counter()
                if mode == "lexical":
                    hits = await store.hybrid_search(case.query, top_k=top_k, mode="lexical")
                    elapsed = (time.perf_counter() - t0) * 1000.0
                elif mode == "vector":
                    hits = await store.hybrid_search(
                        case.query, query_vector=qvec, top_k=top_k, mode="vector"
                    )
                    elapsed = emb_ms + (time.perf_counter() - t0) * 1000.0
                else:
                    hits = await store.hybrid_search(
                        case.query, query_vector=qvec, top_k=top_k, mode="hybrid"
                    )
                    elapsed = emb_ms + (time.perf_counter() - t0) * 1000.0
                results[mode].append((case, hits, elapsed))
    return results


def run_ablation(cases: Sequence[RagEvalCase], *, top_k: int = 10) -> list[ModeSummary]:
    collected = asyncio.run(
        _collect_pg_runs(cases, top_k=top_k, modes=("lexical", "vector", "hybrid"))
    )
    summaries: list[ModeSummary] = []
    for mode in ("lexical", "vector", "hybrid"):
        outcomes = [
            _score_case(case, _extract_hit_ids(hits), elapsed)
            for case, hits, elapsed in collected[mode]
        ]
        summaries.append(_summarize(mode, outcomes))
    gated_outcomes = [
        _score_case(case, _extract_hit_ids(hits, gated=True), elapsed)
        for case, hits, elapsed in collected["hybrid"]
    ]
    summaries.append(_summarize("hybrid_gated", gated_outcomes))
    return summaries


def run_gate_sweep(
    cases: Sequence[RagEvalCase],
    *,
    grid: Sequence[tuple[float, float, float]] = DEFAULT_GATE_SWEEP,
    top_k: int = 10,
) -> list[ModeSummary]:
    """Sweep dual-signal `(min_vec, min_lex, hybrid_vec)` floors on `article_chunk`."""
    collected = asyncio.run(_collect_pg_runs(cases, top_k=top_k, modes=("hybrid",)))
    rows = collected["hybrid"]
    summaries: list[ModeSummary] = []
    for mv, ml, hv in grid:
        label = (
            "raw_hybrid (no gate)"
            if mv <= 0.0 and ml <= 0.0
            else f"gate (vec>={mv:.2f} | lex>={ml:.1f}&vec>={hv:.2f})"
        )
        outcomes = [
            _score_case(case, _extract_hit_ids(hits, custom_gate=(mv, ml, hv)), elapsed)
            for case, hits, elapsed in rows
        ]
        summaries.append(_summarize(label, outcomes))
    return summaries


def render_markdown(summaries: Sequence[ModeSummary]) -> str:
    lines = [
        "# Saudade Agent v2 单轨 PostgreSQL `article_chunk` RAG 消融评测报告",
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


def analyze_corpus_drift(
    cases: Sequence[RagEvalCase],
    indexed: Sequence[IndexedArticleMeta],
    *,
    negative_hits: dict[str, list[ChunkHit]] | None = None,
    neg_vec_threshold: float = 0.60,
) -> CorpusDriftReport:
    """Detect deleted targets, post-verification article edits, and drifted negatives."""
    by_id = {art.article_id: art for art in indexed}
    covered_ids: set[int] = set()
    report = CorpusDriftReport(total_cases=len(cases), indexed_articles=len(indexed))

    for case in cases:
        if case.expected_ids:
            missing = [aid for aid in case.expected_ids if aid not in by_id]
            if missing:
                report.missing_expected.append(
                    {"id": case.id, "query": case.query, "missing_ids": missing}
                )
            stale: list[dict[str, Any]] = []
            for aid in case.expected_ids:
                art = by_id.get(aid)
                if art is None:
                    continue
                covered_ids.add(aid)
                if case.verified_at and art.updated_at and art.updated_at > case.verified_at:
                    stale.append(
                        {
                            "article_id": aid,
                            "title": art.title,
                            "updated_at": art.updated_at,
                            "verified_at": case.verified_at,
                        }
                    )
            if stale:
                report.stale_positives.append(
                    {"id": case.id, "query": case.query, "stale_articles": stale}
                )
        elif negative_hits is not None:
            hits = negative_hits.get(case.id, [])
            high_hits = [
                {
                    "article_id": h.article_id,
                    "title": h.title,
                    "vector_score": round(h.vector_score, 4)
                    if h.vector_score is not None
                    else None,
                    "lexical_score": round(h.lexical_score, 4)
                    if h.lexical_score is not None
                    else None,
                }
                for h in hits[:3]
                if h.vector_score is not None and h.vector_score >= neg_vec_threshold
            ]
            if high_hits:
                report.drifted_negatives.append(
                    {"id": case.id, "type": case.type, "query": case.query, "top_hits": high_hits}
                )

    for art in sorted(indexed, key=lambda a: a.article_id):
        if art.article_id not in covered_ids:
            report.uncovered_articles.append(
                {"article_id": art.article_id, "title": art.title, "updated_at": art.updated_at}
            )
    return report


async def _run_live_drift_check_async(
    cases: Sequence[RagEvalCase],
    *,
    neg_vec_threshold: float = 0.60,
) -> CorpusDriftReport:
    from psycopg import AsyncConnection
    from psycopg.rows import DictRow, dict_row
    from psycopg_pool import AsyncConnectionPool

    dsn = settings.checkpoint_dsn.strip()
    if not dsn:
        raise RuntimeError("CHECKPOINT_DSN must be configured to run live drift check")

    pool: AsyncConnectionPool[AsyncConnection[DictRow]] = AsyncConnectionPool(
        conninfo=dsn,
        connection_class=AsyncConnection[DictRow],
        min_size=1,
        max_size=4,
        kwargs={"autocommit": True, "prepare_threshold": 0, "row_factory": dict_row},
        open=False,
    )
    async with pool:
        await pool.open(wait=True, timeout=10.0)
        async with pool.connection() as conn:
            cur = await conn.execute(
                """
                SELECT article_id, MAX(title) AS title, COUNT(*) AS chunks,
                       MAX(article_version) AS ver,
                       MAX(updated_at)::date::text AS updated_at
                FROM article_chunk
                GROUP BY article_id
                ORDER BY article_id
                """
            )
            rows = await cur.fetchall()
        indexed = [
            IndexedArticleMeta(
                article_id=int(r["article_id"]),
                title=str(r["title"]),
                chunks=int(r["chunks"]),
                version=int(r["ver"]),
                updated_at=str(r["updated_at"]),
            )
            for r in rows
        ]
        store = PostgresChunkStore(pool)
        neg_hits: dict[str, list[ChunkHit]] = {}
        for case in cases:
            if case.expected_ids:
                continue
            vecs = await embed_texts_openai_compatible([case.query], input_kind="query")
            qvec = vecs[0] if vecs else None
            neg_hits[case.id] = await store.hybrid_search(
                case.query, query_vector=qvec, top_k=5, mode="hybrid"
            )
    return analyze_corpus_drift(
        cases, indexed, negative_hits=neg_hits, neg_vec_threshold=neg_vec_threshold
    )


def run_drift_check(
    cases: Sequence[RagEvalCase],
    *,
    neg_vec_threshold: float = 0.60,
) -> CorpusDriftReport:
    """Check an eval case file against the live PostgreSQL `article_chunk` corpus."""
    return asyncio.run(_run_live_drift_check_async(cases, neg_vec_threshold=neg_vec_threshold))


def render_drift_markdown(report: CorpusDriftReport) -> str:
    lines = [
        "# RAG 评测集语料漂移体检报告",
        "",
        f"- 评测用例数：{report.total_cases}",
        f"- 已索引文章数：{report.indexed_articles}",
        f"- 失效目标（文章已删除）：{len(report.missing_expected)}",
        f"- 过期正样本（文章在标注后更新）：{len(report.stale_positives)}",
        f"- 疑似变正的负样本：{len(report.drifted_negatives)}",
        f"- 尚未覆盖的已索引文章：{len(report.uncovered_articles)}",
        "",
    ]
    if report.missing_expected:
        lines.append("## 1. 失效目标（文章已不在索引）")
        for row in report.missing_expected:
            lines.append(f"- `{row['id']}`: missing `{row['missing_ids']}` — {row['query']}")
        lines.append("")
    if report.drifted_negatives:
        lines.append("## 2. 疑似漂移负样本（现网出现高分命中）")
        for row in report.drifted_negatives:
            top = ", ".join(
                f"#{h['article_id']}({h['vector_score']})" for h in row["top_hits"]
            )
            lines.append(f"- `{row['id']}` (`{row['type']}`): {row['query']} → {top}")
        lines.append("")
    if report.uncovered_articles:
        lines.append("## 3. 尚未被评测集覆盖的文章")
        for art in report.uncovered_articles:
            lines.append(f"- `#{art['article_id']}` ({art['updated_at']}): {art['title']}")
        lines.append("")
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description="Run single-track PostgreSQL RAG ablation eval.")
    parser.add_argument("--cases", type=Path, default=DEFAULT_RAG_CASES_PATH)
    parser.add_argument("--top-k", type=int, default=10)
    parser.add_argument(
        "--offline",
        action="store_true",
        help="Run deterministic offline RAG ablation benchmark (no PostgreSQL required).",
    )
    parser.add_argument(
        "--check-drift",
        action="store_true",
        help="Audit eval cases against live article_chunk for corpus drift.",
    )
    parser.add_argument(
        "--sweep", action="store_true", help="Run dual-signal gate threshold sweep."
    )
    parser.add_argument("--report-json", type=Path, default=None)
    parser.add_argument("--report-md", type=Path, default=None)
    args = parser.parse_args()

    if args.check_drift:
        cases = load_rag_cases(args.cases)
        drift = run_drift_check(cases)
        payload: Any = asdict(drift)
        if args.report_json:
            args.report_json.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
            )
        if args.report_md:
            args.report_md.write_text(render_drift_markdown(drift), encoding="utf-8")
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return

    if args.offline:
        from eval.v2.rag_offline import run_offline_ablation

        summaries = run_offline_ablation(top_k=args.top_k)
    else:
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
