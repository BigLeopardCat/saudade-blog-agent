"""Declare-once tool registry for ADR-0041 & ADR-0042 (schema, risk, autonomy, card)."""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from langchain_core.tools import BaseTool
from langchain_core.utils.function_calling import convert_to_openai_tool

from agent.v2.policy import (
    ApprovalItem,
    ApprovalPolicy,
    ApprovalProposal,
    compute_proposal_id,
    requires_confirmation,
)
from agent.v2.state import RiskTier, Role


class AutonomyLevel(StrEnum):
    """Static autonomy upper bound for ADR-0042 Autonomous Steward."""

    OBSERVE = "L0"
    SILENT = "L1"
    NOTIFY = "L2"
    PROPOSE = "L3"
    NEVER = "never"


_AUTONOMY_ORDER: dict[AutonomyLevel, int] = {
    AutonomyLevel.OBSERVE: 0,
    AutonomyLevel.SILENT: 1,
    AutonomyLevel.NOTIFY: 2,
    AutonomyLevel.PROPOSE: 3,
    AutonomyLevel.NEVER: 99,
}


@dataclass(frozen=True)
class CardPresentation:
    """Human-readable HITL confirmation card rendered directly by the tool spec."""

    title: str
    summary: str
    fields: tuple[dict[str, str], ...] = ()


CardRenderer = Callable[[Mapping[str, Any]], CardPresentation]

ALL_TOOL_ROLES: frozenset[Role] = frozenset({
    Role.VISITOR,
    Role.USER,
    Role.ADMIN,
    Role.SUPERADMIN,
})
AUTH_ROLES: frozenset[Role] = frozenset({Role.USER, Role.ADMIN, Role.SUPERADMIN})
ADMIN_ROLES: frozenset[Role] = frozenset({Role.ADMIN, Role.SUPERADMIN})


@dataclass(frozen=True)
class ToolSpec:
    """Single source of truth for a tool's authorization, risk tier, autonomy, and HITL card."""

    tool: BaseTool
    roles: frozenset[Role]
    risk: RiskTier
    autonomy: AutonomyLevel
    card_renderer: CardRenderer | None = None

    @property
    def name(self) -> str:
        return self.tool.name


def default_card_presentation(tool_name: str, args: Mapping[str, Any]) -> CardPresentation:
    """Fallback confirmation card for external/MCP tools without a custom renderer."""
    fields: list[dict[str, str]] = [{"label": "操作", "value": f"外部工具（{tool_name}）"}]
    pairs = [
        f"{k}={str(v)[:80]}"
        for k, v in args.items()
        if v is not None and v != "" and v != []
    ]
    if pairs:
        fields.append({"label": "参数", "value": "；".join(pairs[:4])})
    return CardPresentation(
        title=f"请确认：{tool_name}",
        summary=f"执行 {tool_name}",
        fields=tuple(fields),
    )


class ToolRegistry:
    """Ordered, role-scoped registry driving static prefixes, HITL maps, and Steward policy."""

    def __init__(self, specs: Sequence[ToolSpec] = ()) -> None:
        self._specs: list[ToolSpec] = []
        self._by_name: dict[str, ToolSpec] = {}
        for spec in specs:
            self.register(spec)

    def register(self, spec: ToolSpec) -> None:
        if spec.name in self._by_name:
            raise ValueError(f"Duplicate tool registration: {spec.name}")
        self._specs.append(spec)
        self._by_name[spec.name] = spec

    def spec_for(self, tool_name: str) -> ToolSpec | None:
        return self._by_name.get(tool_name)

    def tools_for_role(self, role: Role) -> list[BaseTool]:
        if role is Role.ZAKO:
            return []
        return [spec.tool for spec in self._specs if role in spec.roles]

    def risk_for(self, tool_name: str, *, strict_mode: bool = False) -> RiskTier:
        """Fail closed to TIER_2_HIGH_WRITE for unregistered external tools."""
        spec = self._by_name.get(tool_name)
        if spec is None:
            return RiskTier.TIER_2_HIGH_WRITE
        if spec.risk is RiskTier.TIER_0_READ:
            return RiskTier.TIER_0_READ
        if strict_mode:
            return RiskTier.TIER_2_HIGH_WRITE
        return spec.risk

    def interrupt_map(
        self,
        role: Role,
        *,
        strict_mode: bool = False,
        policy: ApprovalPolicy | None = None,
    ) -> dict[str, bool]:
        """Build effective `interrupt_on` mapping for a role under `policy`."""
        result: dict[str, bool] = {}
        for spec in self._specs:
            if role not in spec.roles or spec.risk is RiskTier.TIER_0_READ:
                continue
            if policy is None:
                if self.risk_for(spec.name, strict_mode=strict_mode) is RiskTier.TIER_2_HIGH_WRITE:
                    result[spec.name] = True
            elif requires_confirmation(spec.name, policy=policy, strict_mode=strict_mode):
                result[spec.name] = True
        return result

    def steward_tools(
        self,
        *,
        max_autonomy: AutonomyLevel = AutonomyLevel.NOTIFY,
    ) -> list[BaseTool]:
        """Return tools permitted for offline ADR-0042 Steward execution up to `max_autonomy`."""
        ceiling = _AUTONOMY_ORDER[max_autonomy]
        return [
            spec.tool
            for spec in self._specs
            if Role.ADMIN in spec.roles and _AUTONOMY_ORDER[spec.autonomy] <= ceiling
        ]

    def build_proposal(self, tool_calls: Sequence[Mapping[str, Any]]) -> ApprovalProposal:
        """Render a human-readable HITL proposal using each tool's colocated card renderer."""
        items_list: list[ApprovalItem] = []
        first_title = "请确认执行高影响操作"
        for idx, call in enumerate(tool_calls):
            name = str(call.get("name") or "")
            args = dict(call.get("args") or {})
            spec = self._by_name.get(name)
            card = (
                spec.card_renderer(args)
                if spec is not None and spec.card_renderer is not None
                else default_card_presentation(name, args)
            )
            if idx == 0:
                first_title = card.title
            items_list.append(
                ApprovalItem(
                    call_id=str(call.get("id") or ""),
                    tool=name,
                    args=args,
                    summary=card.summary,
                    fields=card.fields,
                )
            )
        items = tuple(items_list)
        title = (
            f"请确认以下 {len(items)} 项操作"
            if len(items) > 1
            else first_title if items else "请确认执行操作"
        )
        return ApprovalProposal(
            title=title,
            items=items,
            proposal_id=compute_proposal_id(items),
        )

    def estimate_schema_tokens(self, role: Role) -> int:
        """Estimate tool schema tokens (~3 chars/token for mixed ASCII JSON + Chinese)."""
        tools = self.tools_for_role(role)
        if not tools:
            return 0
        raw = json.dumps([convert_to_openai_tool(t) for t in tools], ensure_ascii=False)
        return (len(raw) + 2) // 3
