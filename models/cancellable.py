"""Standard LangChain async model I/O behind its synchronous model interface."""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from typing import Any

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessageChunk
from langchain_core.outputs import ChatGenerationChunk
from langchain_openai import ChatOpenAI

from models.transport import current_io
from utils.provider_billing import from_usage


def _extract_and_strip_chunk_telemetry(
    generation: ChatGenerationChunk,
) -> tuple[ChatGenerationChunk, Any | None, dict[str, Any] | None]:
    """Detach cumulative usage/billing from an intermediate chunk to prevent double counting."""
    msg = generation.message
    usage = getattr(msg, "usage_metadata", None)
    resp_meta = dict(getattr(msg, "response_metadata", None) or {})
    gen_info = dict(generation.generation_info or {}) if generation.generation_info else {}
    billing = resp_meta.pop("provider_billing", None) or gen_info.pop("provider_billing", None)
    if usage is None and billing is None:
        return generation, None, None
    cleaned_msg = msg.model_copy(
        update={
            "usage_metadata": None,
            "response_metadata": resp_meta,
        }
    )
    cleaned_gen = generation.model_copy(
        update={
            "message": cleaned_msg,
            "generation_info": gen_info or None,
        }
    )
    return cleaned_gen, usage, billing if isinstance(billing, dict) else None


def _build_final_telemetry_chunk(
    usage: Any | None,
    billing: dict[str, Any] | None,
) -> ChatGenerationChunk:
    resp_meta = {"provider_billing": billing} if billing else {}
    gen_info = {"provider_billing": billing} if billing else None
    return ChatGenerationChunk(
        message=AIMessageChunk(
            content="",
            usage_metadata=usage,
            response_metadata=resp_meta,
        ),
        generation_info=gen_info,
    )


class CancellableModel(BaseChatModel):
    def _convert_chunk_to_generation_chunk(
        self, chunk: Any, default_chunk_class: Any, base_generation_info: Any
    ) -> Any:
        generation = super()._convert_chunk_to_generation_chunk(  # type: ignore[misc]
            chunk, default_chunk_class, base_generation_info
        )
        billing = from_usage(chunk.get("usage"))
        # Preserve the provider extension outside message content and replay parameters.
        if generation is not None and billing:
            msg = generation.message
            response_metadata = {
                **(getattr(msg, "response_metadata", None) or {}),
                "provider_billing": billing,
            }
            generation = generation.model_copy(
                update={
                    "message": msg.model_copy(update={"response_metadata": response_metadata}),
                    "generation_info": {
                        **(generation.generation_info or {}),
                        "provider_billing": billing,
                    },
                }
            )
        return generation

    async def _astream(
        self,
        messages: Any,
        stop: Any = None,
        run_manager: Any = None,
        **kwargs: Any,
    ) -> AsyncIterator[ChatGenerationChunk]:
        """Keep only the final cumulative usage/billing snapshot across streaming chunks.

        Some OpenAI-compatible gateways (e.g. OpenCode) emit cumulative `usage` on multiple
        or every SSE chunk. LangChain's `AIMessageChunk.__add__` sums `usage_metadata` and
        concatenates string fields in `response_metadata`, inflating token counts by 10-60x
        and corrupting `provider_billing_source` (e.g. `"gogo"`).
        """
        last_usage: Any | None = None
        last_billing: dict[str, Any] | None = None
        async for chunk in super()._astream(
            messages, stop=stop, run_manager=None, **kwargs
        ):
            cleaned, usage, billing = _extract_and_strip_chunk_telemetry(chunk)
            if usage is not None:
                last_usage = usage
            if billing is not None:
                last_billing = billing
            if run_manager is not None:
                await run_manager.on_llm_new_token(
                    cleaned.text,
                    chunk=cleaned,
                    logprobs=(cleaned.generation_info or {}).get("logprobs"),
                )
            yield cleaned
        if last_usage is not None or last_billing is not None:
            final_chunk = _build_final_telemetry_chunk(last_usage, last_billing)
            if run_manager is not None:
                await run_manager.on_llm_new_token(
                    final_chunk.text,
                    chunk=final_chunk,
                    logprobs=(final_chunk.generation_info or {}).get("logprobs"),
                )
            yield final_chunk

    def _stream(
        self,
        messages: Any,
        stop: Any = None,
        run_manager: Any = None,
        **kwargs: Any,
    ) -> Iterator[ChatGenerationChunk]:
        io = current_io()
        if io is None:
            last_usage: Any | None = None
            last_billing: dict[str, Any] | None = None
            for chunk in super()._stream(
                messages, stop=stop, run_manager=None, **kwargs
            ):
                cleaned, usage, billing = _extract_and_strip_chunk_telemetry(chunk)
                if usage is not None:
                    last_usage = usage
                if billing is not None:
                    last_billing = billing
                if run_manager is not None:
                    run_manager.on_llm_new_token(
                        cleaned.text,
                        chunk=cleaned,
                        logprobs=(cleaned.generation_info or {}).get("logprobs"),
                    )
                yield cleaned
            if last_usage is not None or last_billing is not None:
                final_chunk = _build_final_telemetry_chunk(last_usage, last_billing)
                if run_manager is not None:
                    run_manager.on_llm_new_token(
                        final_chunk.text,
                        chunk=final_chunk,
                        logprobs=(final_chunk.generation_info or {}).get("logprobs"),
                    )
                yield final_chunk
            return
        for chunk in io.iterate(lambda: self._astream(messages, stop=stop, **kwargs)):
            if run_manager:
                run_manager.on_llm_new_token(
                    chunk.text,
                    chunk=chunk,
                    logprobs=(chunk.generation_info or {}).get("logprobs"),
                )
            yield chunk

    def _generate(
        self, messages: Any, stop: Any = None, run_manager: Any = None, **kwargs: Any
    ) -> Any:
        io = current_io()
        if io is None:
            return super()._generate(messages, stop=stop, run_manager=run_manager, **kwargs)
        parent = super()

        async def result() -> Any:
            yield await parent._agenerate(messages, stop=stop, **kwargs)

        (value,) = io.iterate(result)
        return value


class CancellableChatOpenAI(CancellableModel, ChatOpenAI):
    def _get_request_payload(self, input_: Any, *, stop: Any = None, **kwargs: Any) -> Any:
        from models.request_trace import record_layout

        payload = super()._get_request_payload(input_, stop=stop, **kwargs)
        record_layout(payload, endpoint=self.openai_api_base)
        return payload
