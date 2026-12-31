"""Offline tests for the deterministic RAG ablation benchmark & miss-loop harvester."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

from agent.v2.rag.chunking import chunk_article
from agent.v2.rag.store import ChunkHit, InMemoryChunkStore
from eval.v2.rag_eval import (
    IndexedArticleMeta,
    RagEvalCase,
    analyze_corpus_drift,
    render_drift_markdown,
    render_markdown,
)
from eval.v2.rag_offline import run_offline_ablation
from scripts.eval.harvest_rag_misses import (
    build_candidate_cases,
    harvest_misses,
    load_miss_records,
    push_clusters_to_langfuse,
    render_harvest_markdown,
)
from scripts.eval.harvest_rag_misses import main as harvest_main


def test_in_memory_store_title_boost_ranks_title_match_first() -> None:
    async def _run() -> list[int]:
        store = InMemoryChunkStore()
        c1 = chunk_article(
            article_id=10,
            title="部署手册与环境说明",
            content="这里偶然提到了一次 河灯 留言板 概念，但正文主要是部署脚本和环境变量说明。",
            version=1,
        )
        c2 = chunk_article(
            article_id=20,
            title="河灯留言板重设计",
            content="本文介绍河灯留言板的视觉样式与风控审核流。",
            tags=("河灯", "留言板"),
            version=1,
        )
        await store.upsert_article(10, c1, version=1)
        await store.upsert_article(20, c2, version=1)

        hits = await store.hybrid_search(
            "河灯 留言板", top_k=5, mode="lexical", use_title_boost=True
        )
        return [h.article_id for h in hits]

    ids = asyncio.run(_run())
    assert ids
    assert ids[0] == 20


def test_offline_rag_ablation_metrics_and_markdown() -> None:
    summaries = run_offline_ablation(top_k=10)
    by_mode = {s.mode: s for s in summaries}
    assert set(by_mode) == {"lexical_raw", "lexical_weighted", "hybrid_rrf"}

    raw = by_mode["lexical_raw"]
    weighted = by_mode["lexical_weighted"]
    hybrid = by_mode["hybrid_rrf"]

    assert raw.positive_cases >= 12
    assert raw.negative_cases >= 2
    assert weighted.mrr_10 >= raw.mrr_10
    assert hybrid.recall_5 >= weighted.recall_5
    assert hybrid.ndcg_5 >= weighted.ndcg_5
    assert hybrid.hit_rate_3 >= 90.0
    assert hybrid.negative_rejection_rate == 100.0

    md = render_markdown(summaries)
    assert "| `lexical_raw` |" in md
    assert "| `lexical_weighted` |" in md
    assert "| `hybrid_rrf` |" in md


def test_harvest_rag_misses_dedup_export_and_langfuse(tmp_path: Path) -> None:
    misses_path = tmp_path / "rag_misses.jsonl"
    rows = [
        {
            "ts": "2026-12-30T10:00:00+00:00",
            "query": "  Redis   Cluster 配置 ",
            "mode": "pg_hybrid",
            "raw_count": 2,
            "kept_count": 0,
            "top_score": 0.41,
            "reason": "zero_hit",
        },
        {
            "ts": "2026-12-31T08:00:00+00:00",
            "query": "redis cluster 配置",
            "mode": "pg_lexical",
            "raw_count": 1,
            "kept_count": 0,
            "top_score": 0.48,
            "reason": "zero_hit",
        },
        {
            "ts": "2026-12-31T09:00:00+00:00",
            "query": "Mermaid 全屏 拖拽",
            "mode": "pg_hybrid",
            "raw_count": 3,
            "kept_count": 1,
            "top_score": 0.57,
            "reason": "low_confidence",
        },
    ]
    misses_path.write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n{broken json\n",
        encoding="utf-8",
    )

    loaded = load_miss_records(misses_path)
    assert len(loaded) == 3

    clusters = harvest_misses(loaded, min_count=1, limit=10)
    assert len(clusters) == 2
    assert clusters[0].normalized_query == "redis cluster 配置"
    assert clusters[0].count == 2
    assert clusters[0].zero_hit_count == 2
    assert clusters[0].max_top_score == 0.48
    assert clusters[0].min_top_score == 0.41
    assert set(clusters[0].modes) == {"pg_hybrid", "pg_lexical"}

    cases = build_candidate_cases(clusters)
    assert cases[0]["id"] == "miss_01"
    assert cases[0]["type"] == "harvested_miss"
    assert cases[0]["expected_ids"] == []

    md = render_harvest_markdown(clusters, total_records=len(loaded))
    assert "Redis Cluster 配置" in md

    created_datasets: list[str] = []
    created_items: list[dict[str, Any]] = []

    class _FakeLangfuse:
        def create_dataset(self, *, name: str) -> None:
            created_datasets.append(name)

        def create_dataset_item(self, **kwargs: Any) -> None:
            created_items.append(kwargs)

        def flush(self) -> None:
            pass

    pushed = push_clusters_to_langfuse(
        clusters, dataset_name="rag-miss-loop", client=_FakeLangfuse()
    )
    assert pushed == 2
    assert created_datasets == ["rag-miss-loop"]
    assert len(created_items) == 2

    out_md = tmp_path / "report.md"
    out_cases = tmp_path / "candidates.jsonl"
    out_json = tmp_path / "report.json"
    rc = harvest_main(
        [
            "--input",
            str(misses_path),
            "--report-md",
            str(out_md),
            "--report-json",
            str(out_json),
            "--export-cases",
            str(out_cases),
        ]
    )
    assert rc == 0
    assert out_md.exists()
    assert out_json.exists()
    exported_lines = [
        json.loads(line)
        for line in out_cases.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert len(exported_lines) == 2


def test_analyze_corpus_drift_detects_deleted_stale_negatives_and_uncovered() -> None:
    cases = [
        RagEvalCase("c1", "exact", "deleted target", (999,), verified_at="2026-12-20"),
        RagEvalCase("c2", "exact", "stale target", (129,), verified_at="2026-12-20"),
        RagEvalCase("c3", "negative", "quantum computing", (), verified_at="2026-12-20"),
    ]
    indexed = [
        IndexedArticleMeta(129, "RAG 架构", 6, 2, "2026-12-30"),
        IndexedArticleMeta(151, "量子计算底层原理", 11, 1, "2026-12-30"),
    ]
    neg_hits = {
        "c3": [
            ChunkHit(
                article_id=151,
                title="量子计算底层原理",
                section_path="",
                snippet="...",
                rrf_score=0.03,
                lexical_score=0.5,
                vector_score=0.72,
            )
        ]
    }
    report = analyze_corpus_drift(cases, indexed, negative_hits=neg_hits, neg_vec_threshold=0.60)
    assert report.has_drift is True
    assert len(report.missing_expected) == 1
    assert report.missing_expected[0]["missing_ids"] == [999]
    assert len(report.stale_positives) == 1
    assert report.stale_positives[0]["id"] == "c2"
    assert len(report.drifted_negatives) == 1
    assert report.drifted_negatives[0]["top_hits"][0]["article_id"] == 151
    assert [a["article_id"] for a in report.uncovered_articles] == [151]

    md = render_drift_markdown(report)
    assert "失效目标" in md
    assert "#151" in md
