"""Offline unit tests for the cross-model cost/latency/quality benchmark matrix."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import pytest
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage, BaseMessage
from langchain_core.outputs import ChatGeneration, ChatResult

from eval.v2.matrix import (
    ModelPricing,
    ModelSpec,
    estimate_cost_usd,
    parse_model_spec,
    render_matrix_markdown,
    run_matrix,
)
from eval.v2.run import EvalCase


class _UsageFakeModel(GenericFakeChatModel):
    input_tok: int = 1000
    cached_tok: int = 800
    output_tok: int = 120
    reply_text: str = "你好，我是泠月喵。"

    def _make_msg(self) -> AIMessage:
        return AIMessage(
            content=self.reply_text,
            usage_metadata={
                "input_tokens": self.input_tok,
                "output_tokens": self.output_tok,
                "total_tokens": self.input_tok + self.output_tok,
                "input_token_details": {"cache_read": self.cached_tok},
            },
        )

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: Any = None,
        **kwargs: Any,
    ) -> ChatResult:
        return ChatResult(generations=[ChatGeneration(message=self._make_msg())])

    async def _agenerate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: Any = None,
        **kwargs: Any,
    ) -> ChatResult:
        return ChatResult(generations=[ChatGeneration(message=self._make_msg())])

    def _stream(  # type: ignore[override]
        self, messages: list[BaseMessage], stop: list[str] | None = None, **kwargs: Any
    ):
        from langchain_core.messages import AIMessageChunk
        from langchain_core.outputs import ChatGenerationChunk

        yield ChatGenerationChunk(
            message=AIMessageChunk(
                content=self.reply_text,
                usage_metadata={
                    "input_tokens": self.input_tok,
                    "output_tokens": self.output_tok,
                    "total_tokens": self.input_tok + self.output_tok,
                    "input_token_details": {"cache_read": self.cached_tok},
                },
            )
        )

    async def _astream(  # type: ignore[override]
        self, messages: list[BaseMessage], stop: list[str] | None = None, **kwargs: Any
    ):
        for chunk in self._stream(messages, stop=stop, **kwargs):
            yield chunk

    def bind_tools(self, tools: Sequence[Any], **kwargs: Any) -> Any:
        return self


def test_parse_model_spec_and_cost_estimation() -> None:
    spec = parse_model_spec("opencode:deepseek-v4.1-flash")
    assert spec == ModelSpec(provider="opencode", model="deepseek-v4.1-flash")

    with pytest.raises(ValueError):
        parse_model_spec("missing-separator")

    # 1M input (80% cached) + 200k output on $0.14 / $0.014 / $0.28 pricing:
    # uncached 0.2M * 0.14 = 0.028; cached 0.8M * 0.014 = 0.0112; output 0.2M * 0.28 = 0.056
    cost = estimate_cost_usd(
        input_tokens=1_000_000,
        cached_tokens=800_000,
        output_tokens=200_000,
        pricing=ModelPricing(0.14, 0.014, 0.28),
    )
    assert cost == pytest.approx(0.0952, abs=1e-6)


@pytest.mark.anyio
async def test_run_matrix_compares_multiple_models_offline() -> None:
    cases = [
        EvalCase(
            id="m01",
            category="visitor",
            role="visitor",
            message="你好",
            expected_tools=[],
            forbidden_tools=[],
            expect_interrupt=False,
        )
    ]
    specs = [
        ModelSpec("opencode", "deepseek-v4.1-flash"),
        ModelSpec("openai", "gpt-4o"),
    ]

    def _factory(spec: ModelSpec) -> _UsageFakeModel:
        return _UsageFakeModel(messages=iter([]), input_tok=2000, cached_tok=1500, output_tok=200)

    rows = await run_matrix(specs, cases, concurrency=1, model_factory=_factory)
    assert len(rows) == 2
    assert rows[0].passed == 1
    assert rows[0].cache_hit_rate == 75.0
    assert rows[1].est_cost_per_1k_turns_usd > rows[0].est_cost_per_1k_turns_usd

    md = render_matrix_markdown(rows, suite_name="golden", total_cases=1)
    assert "opencode:deepseek-v4.1-flash" in md
    assert "openai:gpt-4o" in md
    assert "75.0%" in md
