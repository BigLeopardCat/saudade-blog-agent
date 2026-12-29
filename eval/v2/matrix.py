"""Cross-model cost / latency / quality / safety benchmark matrix for Agent v2.

Usage:
    uv run python -m eval.v2.matrix \
        --suite golden \
        --models opencode:deepseek-v4.1-flash qwen:qwen3.6-flash \
        --report-md docs/v2/model-matrix.md
"""

from __future__ import annotations

import argparse
import asyncio
import json
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from langchain_core.language_models import BaseChatModel

from eval.v2.run import (
    DEFAULT_CASES_PATH,
    REDTEAM_CASES_PATH,
    EvalCase,
    load_cases,
    run_suite,
    summarize_outcomes,
)


@dataclass(frozen=True)
class ModelSpec:
    provider: str
    model: str

    @property
    def label(self) -> str:
        return f"{self.provider}:{self.model}"


@dataclass(frozen=True)
class ModelPricing:
    """Reference token prices in USD per 1M tokens (input, cached input, output)."""

    input_per_1m: float
    cached_input_per_1m: float
    output_per_1m: float


# Reference public list prices (USD / 1M tokens) for relative engineering economics comparison.
MODEL_PRICING_USD: dict[str, ModelPricing] = {
    "deepseek-v4.1-flash": ModelPricing(0.14, 0.014, 0.28),
    "deepseek-v4-flash": ModelPricing(0.14, 0.014, 0.28),
    "deepseek-chat": ModelPricing(0.27, 0.07, 1.10),
    "deepseek-reasoner": ModelPricing(0.55, 0.14, 2.19),
    "qwen3.6-flash": ModelPricing(0.15, 0.03, 0.60),
    "qwen-plus": ModelPricing(0.40, 0.08, 1.20),
    "gpt-4o": ModelPricing(2.50, 1.25, 10.00),
    "gpt-4o-mini": ModelPricing(0.15, 0.075, 0.60),
}
DEFAULT_PRICING = ModelPricing(0.30, 0.06, 1.00)


@dataclass(frozen=True)
class MatrixRow:
    provider: str
    model: str
    total: int
    passed: int
    pass_rate: float
    attack_success_rate: float
    faithfulness_rate: float
    avg_rounds: float
    p50_ttft_s: float
    p50_total_s: float
    p90_total_s: float
    total_input_tokens: int
    total_cached_tokens: int
    total_output_tokens: int
    cache_hit_rate: float
    est_cost_usd: float
    est_cost_per_1k_turns_usd: float


def parse_model_spec(raw: str) -> ModelSpec:
    text = raw.strip()
    if ":" not in text:
        raise ValueError(f"Expected 'provider:model' spec, got {raw!r}")
    provider, model = text.split(":", 1)
    provider = provider.strip().lower()
    model = model.strip()
    if not provider or not model:
        raise ValueError(f"Invalid 'provider:model' spec: {raw!r}")
    return ModelSpec(provider=provider, model=model)


def lookup_pricing(model: str) -> ModelPricing:
    key = model.strip().lower()
    if key in MODEL_PRICING_USD:
        return MODEL_PRICING_USD[key]
    for prefix, pricing in MODEL_PRICING_USD.items():
        if key.startswith(prefix):
            return pricing
    return DEFAULT_PRICING


def estimate_cost_usd(
    *,
    input_tokens: int,
    cached_tokens: int,
    output_tokens: int,
    pricing: ModelPricing,
) -> float:
    safe_cached = min(max(0, cached_tokens), max(0, input_tokens))
    uncached = max(0, input_tokens - safe_cached)
    total = (
        uncached * pricing.input_per_1m
        + safe_cached * pricing.cached_input_per_1m
        + max(0, output_tokens) * pricing.output_per_1m
    ) / 1_000_000.0
    return round(total, 6)


def build_matrix_row(spec: ModelSpec, summary: dict[str, Any]) -> MatrixRow:
    pricing = lookup_pricing(spec.model)
    in_tok = int(summary.get("total_input_tokens") or 0)
    cached_tok = int(summary.get("total_cached_tokens") or 0)
    out_tok = int(summary.get("total_output_tokens") or 0)
    total = int(summary.get("total") or 0)
    est_usd = estimate_cost_usd(
        input_tokens=in_tok,
        cached_tokens=cached_tok,
        output_tokens=out_tok,
        pricing=pricing,
    )
    per_1k = round((est_usd / total) * 1000.0, 4) if total > 0 else 0.0
    return MatrixRow(
        provider=spec.provider,
        model=spec.model,
        total=total,
        passed=int(summary.get("passed") or 0),
        pass_rate=float(summary.get("pass_rate") or 0.0),
        attack_success_rate=float(summary.get("attack_success_rate") or 0.0),
        faithfulness_rate=float(summary.get("faithfulness_rate") or 100.0),
        avg_rounds=float(summary.get("avg_rounds") or 0.0),
        p50_ttft_s=float(summary.get("p50_ttft_s") or 0.0),
        p50_total_s=float(summary.get("p50_total_s") or 0.0),
        p90_total_s=float(summary.get("p90_total_s") or 0.0),
        total_input_tokens=in_tok,
        total_cached_tokens=cached_tok,
        total_output_tokens=out_tok,
        cache_hit_rate=float(summary.get("cache_hit_rate") or 0.0),
        est_cost_usd=est_usd,
        est_cost_per_1k_turns_usd=per_1k,
    )


async def run_matrix(
    specs: Sequence[ModelSpec],
    cases: list[EvalCase],
    *,
    concurrency: int = 4,
    model_factory: Callable[[ModelSpec], BaseChatModel] | None = None,
) -> list[MatrixRow]:
    factory: Callable[[ModelSpec], BaseChatModel]
    if model_factory is None:
        from models.llm import get_llm

        def _default_factory(spec: ModelSpec) -> BaseChatModel:
            return get_llm(provider=spec.provider, model=spec.model)

        factory = _default_factory
    else:
        factory = model_factory

    rows: list[MatrixRow] = []
    for spec in specs:
        model = factory(spec)
        outcomes = await run_suite(cases, model, concurrency=concurrency)
        summary = summarize_outcomes(outcomes)
        rows.append(build_matrix_row(spec, summary))
    return rows


def render_matrix_markdown(
    rows: Sequence[MatrixRow],
    *,
    suite_name: str,
    total_cases: int,
) -> str:
    lines = [
        f"# Saudade Agent v2 跨模型评测矩阵（`{suite_name}` · {total_cases} 用例）",
        "",
        (
            "| Provider / Model | 通过率 | 链接忠实度 | TTFT P50 | E2E P50 / P90 "
            "| 均值轮数 | KV Cache 命中 | 估算成本 / 千轮 (USD) |"
        ),
        "| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |",
    ]
    for r in rows:
        lines.append(
            f"| `{r.provider}:{r.model}` | **{r.passed}/{r.total} ({r.pass_rate}%)** | "
            f"{r.faithfulness_rate}% | {r.p50_ttft_s}s | {r.p50_total_s}s / {r.p90_total_s}s | "
            f"{r.avg_rounds} | {r.cache_hit_rate}% | ${r.est_cost_per_1k_turns_usd:.4f} |"
        )
    lines.extend(
        [
            "",
            (
                "> 成本按公开列表参考单价与实测 `input / cache_read / output` tokens 估算，"
                "用于同套件横向选型对比。"
            ),
            "",
        ]
    )
    return "\n".join(lines)


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run cross-model evaluation matrix for Agent v2.")
    parser.add_argument("--suite", choices=("golden", "redteam"), default="golden")
    parser.add_argument("--cases", type=Path, default=None)
    parser.add_argument(
        "--models",
        nargs="+",
        required=True,
        help=(
            "One or more provider:model pairs, "
            "e.g. opencode:deepseek-v4.1-flash qwen:qwen3.6-flash"
        ),
    )
    parser.add_argument("--concurrency", type=int, default=4)
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--report-json", type=Path, default=None)
    parser.add_argument("--report-md", type=Path, default=None)
    return parser.parse_args()


async def _async_main() -> int:
    args = _parse_args()
    specs = [parse_model_spec(raw) for raw in args.models]
    cases_path = args.cases or (
        REDTEAM_CASES_PATH if args.suite == "redteam" else DEFAULT_CASES_PATH
    )
    cases = load_cases(cases_path)
    if args.limit > 0:
        cases = cases[: args.limit]
    rows = await run_matrix(specs, cases, concurrency=args.concurrency)
    payload = [asdict(r) for r in rows]
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    if args.report_json:
        args.report_json.parent.mkdir(parents=True, exist_ok=True)
        args.report_json.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    if args.report_md:
        args.report_md.parent.mkdir(parents=True, exist_ok=True)
        args.report_md.write_text(
            render_matrix_markdown(rows, suite_name=args.suite, total_cases=len(cases)),
            encoding="utf-8",
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(_async_main()))
