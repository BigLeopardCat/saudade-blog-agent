"""Official LangChain 1.x `create_agent` runtime for Saudade Agent v2.1 (ADR-0041).

Replaces hand-rolled graph nodes and message slicing with standard middleware:
- `EphemeralContextMiddleware`: per-turn time/page injection without mutating checkpoints.
- `ToolCallIdMiddleware`: exposes active `tool_call_id` for deterministic Idempotency-Keys.
- `SummarizationMiddleware`: observation-aware history summarization (24k tokens, keep 8k).
- `ToolCallLimitMiddleware`: graceful per-run tool budget instead of recursion crashes.
- `HumanInTheLoopMiddleware`: static tool-name HITL supporting approve / edit / reject.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Iterable, Sequence
from typing import Any

from langchain.agents import create_agent
from langchain.agents.middleware import (
    AgentMiddleware,
    HumanInTheLoopMiddleware,
    InterruptOnConfig,
    SummarizationMiddleware,
    ToolCallLimitMiddleware,
)
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, AnyMessage, BaseMessage, ToolMessage
from langchain_core.tools import BaseTool
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.types import Command

from agent.v2.fallback import FallbackStats, ResilientModelFallbackMiddleware
from agent.v2.middleware import (
    OBSERVATION_MASK_MIN_CHARS,
    EphemeralContextMiddleware,
    ToolCallIdMiddleware,
    mask_stale_tool_observations,
    mask_tool_content,
    strip_stale_inline_images,
)
from agent.v2.policy import (
    ApprovalPolicy,
    build_proposal,
    classify_risk,
    is_immutable_confirm_tool,
    requires_confirmation,
)
from agent.v2.prompt import build_system_prompt
from agent.v2.registry import ToolRegistry
from agent.v2.state import RiskTier, Role, RunContext

logger = logging.getLogger(__name__)

ABANDONED_HITL_NOTE = "用户未确认该操作，已转向新话题。"
SUMMARY_TRIGGER_TOKENS = 24_000
SUMMARY_KEEP_TOKENS = 8_000
SUMMARY_TRIM_TOKENS = 32_000
DEFAULT_TOOL_RUN_LIMIT = 8
_VISION_BLOCK_TOKENS = 1_000


def estimate_messages_tokens(messages: Iterable[Any]) -> int:
    """Estimate token count with CJK-aware text weighting and realistic image-block cost.

    ASCII averages ~4 chars/token while CJK averages ~1.5 chars/token. Base64 image
    payloads are charged as fixed vision tokens (~1000) rather than raw base64 length.
    """
    total = 0
    for msg in messages:
        total += 4  # role / message framing overhead
        content = getattr(msg, "content", msg)
        if isinstance(content, str):
            total += _estimate_text_tokens(content)
        elif isinstance(content, list):
            for block in content:
                if isinstance(block, str):
                    total += _estimate_text_tokens(block)
                elif isinstance(block, dict):
                    btype = str(block.get("type") or "")
                    if btype in {"image_url", "image"}:
                        total += _VISION_BLOCK_TOKENS
                    else:
                        total += _estimate_text_tokens(str(block.get("text") or ""))
        tool_calls = getattr(msg, "tool_calls", None)
        if tool_calls:
            try:
                serialized = json.dumps(tool_calls, ensure_ascii=False, default=str)
                total += _estimate_text_tokens(serialized)
            except Exception:  # noqa: BLE001
                total += 64
    return total


def _estimate_text_tokens(text: str) -> int:
    if not text:
        return 0
    ascii_chars = sum(1 for ch in text if ord(ch) < 128)
    non_ascii_chars = len(text) - ascii_chars
    return int(ascii_chars / 4.0 + non_ascii_chars / 1.5) + 1


def estimate_effective_messages_tokens(messages: Iterable[Any]) -> int:
    """Count tokens on the post-masking view actually seen by the main model.

    Aligns `SummarizationMiddleware` trigger checks with `EphemeralContextMiddleware`
    so raw checkpoint tool dumps and stale inline images do not fire premature
    summarization (which would invalidate hot KV prompt cache).
    """
    msg_list = list(messages)
    if not msg_list:
        return 0
    if all(isinstance(msg, BaseMessage) for msg in msg_list):
        prepared = strip_stale_inline_images(msg_list)
        prepared = mask_stale_tool_observations(prepared)
        return estimate_messages_tokens(prepared)
    return estimate_messages_tokens(msg_list)


def fold_messages_for_summary(
    messages: Sequence[AnyMessage],
    *,
    min_chars: int = OBSERVATION_MASK_MIN_CHARS,
) -> list[AnyMessage]:
    """Strip inline images and fold oversized ToolMessages before summarization.

    Prevents raw multi-thousand-char tool outputs from exhausting the summary
    trim budget and silently dropping earlier user intents.
    """
    stripped = strip_stale_inline_images(messages, keep_recent_image_turns=0)
    return [
        msg.model_copy(update={"content": mask_tool_content(str(msg.name or ""), msg.content)})
        if (
            isinstance(msg, ToolMessage)
            and isinstance(msg.content, str)
            and len(msg.content) > min_chars
        )
        else msg
        for msg in stripped
    ]


class ObservationAwareSummarizationMiddleware(SummarizationMiddleware):
    """`SummarizationMiddleware` that pre-folds bulky tool dumps before summary trimming."""

    def _trim_messages_for_summary(self, messages: list[AnyMessage]) -> list[AnyMessage]:
        folded = fold_messages_for_summary(messages)
        return super()._trim_messages_for_summary(folded)


def resolve_recursion_limit(max_tool_calls: int = DEFAULT_TOOL_RUN_LIMIT) -> int:
    """Budget enough LangGraph supersteps for middleware-wrapped `create_agent` graphs.

    Each `before_model` / `after_model` middleware hook compiles to its own graph node,
    so a single tool round consumes ~5-6 supersteps. Give `ToolCallLimitMiddleware`
    headroom to stop gracefully instead of hitting `GraphRecursionError` mid-turn.
    """
    return max(48, max(1, max_tool_calls) * 6 + 16)


def find_dangling_tool_calls(messages: Sequence[AnyMessage]) -> list[dict[str, Any]]:
    """Return tool calls from AIMessages that have no matching ToolMessage in `messages`."""
    answered_ids = {
        str(msg.tool_call_id)
        for msg in messages
        if isinstance(msg, ToolMessage) and msg.tool_call_id
    }
    dangling: list[dict[str, Any]] = []
    for msg in messages:
        if not isinstance(msg, AIMessage) or not msg.tool_calls:
            continue
        for call in msg.tool_calls:
            cid = str(call.get("id") or "")
            if cid and cid not in answered_ids:
                dangling.append(dict(call))
    return dangling


def build_abandoned_tool_messages(calls: Sequence[dict[str, Any]]) -> list[ToolMessage]:
    """Build cancellation ToolMessages closing out abandoned HITL / interrupted tool calls."""
    return [
        ToolMessage(
            content=ABANDONED_HITL_NOTE,
            name=str(call.get("name") or ""),
            tool_call_id=str(call.get("id") or ""),
            status="error",
        )
        for call in calls
        if str(call.get("id") or "")
    ]


def _find_call_id(
    messages: Sequence[AnyMessage] | None,
    name: str,
    args: dict[str, Any],
    used: set[str],
) -> str:
    if not messages:
        return ""
    for msg in reversed(messages):
        if isinstance(msg, AIMessage) and msg.tool_calls:
            for call in msg.tool_calls:
                cid = str(call.get("id") or "")
                if (
                    cid
                    and cid not in used
                    and call.get("name") == name
                    and dict(call.get("args") or {}) == args
                ):
                    used.add(cid)
                    return cid
            break
    return ""


def format_interrupt_proposal(
    raw_value: Any,
    *,
    registry: ToolRegistry | None = None,
    messages: Sequence[AnyMessage] | None = None,
) -> dict[str, Any]:
    """Translate official `HumanInTheLoopMiddleware` interrupt payload into `ApprovalProposal`."""
    if not isinstance(raw_value, dict):
        return {}
    if raw_value.get("kind") == "hitl_approval":
        return dict(raw_value)
    action_requests = raw_value.get("action_requests")
    if isinstance(action_requests, list):
        used_ids: set[str] = set()
        calls: list[dict[str, Any]] = []
        for idx, req in enumerate(action_requests):
            if not isinstance(req, dict):
                continue
            name = str(req.get("name") or "")
            args = dict(req.get("args") or {})
            cid = str(req.get("id") or "") or _find_call_id(messages, name, args, used_ids)
            calls.append({"id": cid or f"hitl_{idx}", "name": name, "args": args})
        proposal = (
            registry.build_proposal(calls)
            if registry is not None
            else build_proposal(calls)
        )
        return proposal.to_dict()
    return dict(raw_value)


def count_interrupt_actions(raw_value: Any) -> int:
    """Count pending HITL action requests in an interrupt payload (minimum 1)."""
    if isinstance(raw_value, dict):
        action_requests = raw_value.get("action_requests")
        if isinstance(action_requests, list) and action_requests:
            return len(action_requests)
        items = raw_value.get("items")
        if isinstance(items, list) and items:
            return len(items)
    return 1


def build_hitl_resume_command(
    decision: str,
    *,
    count: int = 1,
    feedback: str = "",
    edited_action: dict[str, Any] | None = None,
) -> Command[Any]:
    """Build an official `HumanInTheLoopMiddleware` resume `Command`."""
    normalized = decision.strip().lower()
    n = max(1, count)
    if normalized == "approve":
        decisions: list[dict[str, Any]] = [{"type": "approve"} for _ in range(n)]
    elif normalized == "edit" and isinstance(edited_action, dict):
        decisions = [{"type": "edit", "edited_action": edited_action}] + [
            {"type": "approve"} for _ in range(n - 1)
        ]
    else:
        reason = (
            f"用户取消了本次操作，并补充说明：{feedback.strip()}"
            if feedback.strip()
            else "用户取消了本次操作，未执行任何写入。"
        )
        decisions = [{"type": "reject", "message": reason} for _ in range(n)]
    return Command(resume={"decisions": decisions})


def _make_approval_predicate(tool_name: str, *, strict_mode: bool) -> Any:
    """Build a runtime `when` predicate evaluating per-run `RunContext.approval_policy`."""

    def _should_confirm(req: Any) -> bool:
        runtime_obj = getattr(req, "runtime", None)
        ctx = getattr(runtime_obj, "context", None)
        raw_policy = getattr(ctx, "approval_policy", None)
        policy = (
            raw_policy
            if isinstance(raw_policy, ApprovalPolicy)
            else ApprovalPolicy.from_mapping(raw_policy)
            if isinstance(raw_policy, dict)
            else None
        )
        tool_call = getattr(req, "tool_call", None)
        args = tool_call.get("args") if isinstance(tool_call, dict) else None
        return requires_confirmation(
            tool_name,
            args=args if isinstance(args, dict) else None,
            policy=policy,
            strict_mode=strict_mode,
        )

    return _should_confirm


def _resolve_interrupt_map(
    tools: Sequence[BaseTool],
    role: Role,
    *,
    strict_approval: bool,
    registry: ToolRegistry | None,
) -> dict[str, bool | InterruptOnConfig]:
    interrupt_on: dict[str, bool | InterruptOnConfig] = {}
    for tool in tools:
        spec = registry.spec_for(tool.name) if registry is not None else None
        if spec is not None and role not in spec.roles:
            continue
        base_tier = (
            spec.risk
            if spec is not None
            else classify_risk(tool.name, strict_mode=False)
        )
        if base_tier is RiskTier.TIER_0_READ:
            continue
        if is_immutable_confirm_tool(tool.name):
            interrupt_on[tool.name] = True
            continue
        interrupt_on[tool.name] = InterruptOnConfig(
            allowed_decisions=["approve", "edit", "reject"],
            when=_make_approval_predicate(tool.name, strict_mode=strict_approval),
        )
    return interrupt_on


def build_graph(
    *,
    model: BaseChatModel,
    tools: Sequence[BaseTool],
    role: Role,
    checkpointer: BaseCheckpointSaver[Any] | None = None,
    strict_approval: bool = False,
    registry: ToolRegistry | None = None,
    max_tool_calls: int = DEFAULT_TOOL_RUN_LIMIT,
    summary_model: BaseChatModel | None = None,
    summary_fallback_models: Sequence[BaseChatModel] = (),
    enable_summarization: bool | None = None,
    fallback_models: Sequence[BaseChatModel] = (),
    fallback_stats: FallbackStats | None = None,
) -> Any:
    """Compile the official LangChain 1.x `create_agent` graph for a fixed caller role."""
    tool_list = list(tools)
    interrupt_on = _resolve_interrupt_map(
        tool_list,
        role,
        strict_approval=strict_approval,
        registry=registry,
    )
    # LangChain 1.x `create_agent` runs `after_model` hooks in REVERSE list order.
    # Place `HumanInTheLoopMiddleware` BEFORE `ToolCallLimitMiddleware` so budget checks
    # run FIRST (never prompting the user for an over-budget call or double-answering a
    # rejected `tool_call_id` with HTTP 400).
    middleware: list[AgentMiddleware[Any, Any]] = [
        EphemeralContextMiddleware(),
        ToolCallIdMiddleware(tool_budget=max_tool_calls),
    ]
    if fallback_models:
        middleware.append(
            ResilientModelFallbackMiddleware(fallback_models, stats=fallback_stats)
        )
    if enable_summarization is not False:
        active_summary_model: Any = summary_model or model
        if hasattr(active_summary_model, "with_retry"):
            summary_backups = list(summary_fallback_models or fallback_models)
            if summary_backups and hasattr(active_summary_model, "with_fallbacks"):
                active_summary_model = active_summary_model.with_fallbacks(summary_backups)
            middleware.append(
                ObservationAwareSummarizationMiddleware(
                    model=active_summary_model,
                    trigger=("tokens", SUMMARY_TRIGGER_TOKENS),
                    keep=("tokens", SUMMARY_KEEP_TOKENS),
                    token_counter=estimate_effective_messages_tokens,
                    trim_tokens_to_summarize=SUMMARY_TRIM_TOKENS,
                )
            )
        elif enable_summarization is True:
            logger.warning(
                "[v2.graph] enable_summarization=True but summary model %s lacks with_retry; "
                "skipping SummarizationMiddleware",
                type(active_summary_model).__name__,
            )
    if interrupt_on:
        middleware.append(HumanInTheLoopMiddleware(interrupt_on=interrupt_on))
    middleware.append(ToolCallLimitMiddleware(run_limit=max_tool_calls))

    return create_agent(
        model=model,
        tools=tool_list,
        system_prompt=build_system_prompt(role),
        context_schema=RunContext,
        middleware=middleware,
        checkpointer=checkpointer,
    )
