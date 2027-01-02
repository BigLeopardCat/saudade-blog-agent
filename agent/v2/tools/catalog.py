"""Declare-once ToolRegistry assembly for all built-in and extension tools (ADR-0041)."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from typing import Any

from langchain_core.tools import BaseTool

from agent.v2.client import BlogV1Client
from agent.v2.memory import UserMemoryStore
from agent.v2.policy import TOOL_BASE_TIER, _build_item_presentation
from agent.v2.registry import (
    ADMIN_ROLES,
    ALL_TOOL_ROLES,
    AUTH_ROLES,
    AutonomyLevel,
    CardPresentation,
    ToolRegistry,
    ToolSpec,
)
from agent.v2.state import RiskTier, Role
from agent.v2.steward.store import StewardStore
from agent.v2.tools.admin import build_admin_tools
from agent.v2.tools.me import build_me_tools
from agent.v2.tools.public import build_public_tools

_AUTONOMY_BY_TOOL: dict[str, AutonomyLevel] = {
    # L0 Observe (read-only)
    "search_articles": AutonomyLevel.OBSERVE,
    "read_article": AutonomyLevel.OBSERVE,
    "browse_site": AutonomyLevel.OBSERVE,
    "my_inbox": AutonomyLevel.OBSERVE,
    "my_activity": AutonomyLevel.OBSERVE,
    "admin_overview": AutonomyLevel.OBSERVE,
    "admin_diagnostics": AutonomyLevel.OBSERVE,
    "admin_report": AutonomyLevel.OBSERVE,
    "admin_list": AutonomyLevel.OBSERVE,
    "ops_daily_brief": AutonomyLevel.OBSERVE,
    "ops_content_audit": AutonomyLevel.OBSERVE,
    "ops_audit_log": AutonomyLevel.OBSERVE,
    "ops_feedback_digest": AutonomyLevel.OBSERVE,
    "ops_list_escalations": AutonomyLevel.OBSERVE,
    "iot_list_devices": AutonomyLevel.OBSERVE,
    "iot_device_telemetry": AutonomyLevel.OBSERVE,
    # L1 Silent reversible housekeeping
    "admin_manage_taxonomy": AutonomyLevel.SILENT,
    "admin_manage_todo": AutonomyLevel.SILENT,
    "admin_manage_gallery": AutonomyLevel.SILENT,
    "ops_memory": AutonomyLevel.NOTIFY,
    "ops_proposals": AutonomyLevel.PROPOSE,
    "ops_upload_gallery_image": AutonomyLevel.NOTIFY,
    "iot_oled_display": AutonomyLevel.SILENT,
    # L2 Act & notify (reversible admin ops)
    "admin_moderate": AutonomyLevel.NOTIFY,
    "admin_manage_account": AutonomyLevel.NOTIFY,
    "ops_resolve_escalation": AutonomyLevel.NOTIFY,
    "manage_schedule": AutonomyLevel.NOTIFY,
    # L3 Propose only (content publication / edits)
    "admin_manage_article": AutonomyLevel.PROPOSE,
    "admin_edit_article": AutonomyLevel.PROPOSE,
    "admin_manage_talk": AutonomyLevel.PROPOSE,
    "admin_image_generation": AutonomyLevel.PROPOSE,
    # NEVER autonomous (browser UI, personal user actions, destructive/sanction/broadcast)
    "page_action": AutonomyLevel.NEVER,
    "my_action": AutonomyLevel.NEVER,
    "my_delete_notifications": AutonomyLevel.NEVER,
    "my_delete_messages": AutonomyLevel.NEVER,
    "my_support": AutonomyLevel.NEVER,
    "request_operator_decision": AutonomyLevel.NEVER,
    "admin_delete_records": AutonomyLevel.NEVER,
    "admin_sanction_account": AutonomyLevel.NEVER,
    "admin_publish_announcement": AutonomyLevel.NEVER,
    "admin_reply_comment": AutonomyLevel.NEVER,
    "generate_image": AutonomyLevel.NEVER,
    "cancel_schedule": AutonomyLevel.NEVER,
    "schedule_action": AutonomyLevel.NEVER,
    "iot_send_command": AutonomyLevel.NEVER,
}


def _policy_card_renderer(tool_name: str) -> Callable[[Mapping[str, Any]], CardPresentation]:
    def _render(args: Mapping[str, Any]) -> CardPresentation:
        title, summary, fields = _build_item_presentation(tool_name, args)
        return CardPresentation(title=title, summary=summary, fields=fields)

    return _render


def _spec_for_tool(tool: BaseTool, roles: frozenset[Role]) -> ToolSpec:
    risk = TOOL_BASE_TIER.get(tool.name, RiskTier.TIER_2_HIGH_WRITE)
    autonomy = _AUTONOMY_BY_TOOL.get(tool.name, AutonomyLevel.NEVER)
    renderer = _policy_card_renderer(tool.name) if risk is not RiskTier.TIER_0_READ else None
    return ToolSpec(
        tool=tool,
        roles=roles,
        risk=risk,
        autonomy=autonomy,
        card_renderer=renderer,
    )


def build_tool_registry(
    *,
    role: Role = Role.ADMIN,
    client: BlogV1Client | None = None,
    semantic_search: Callable[[str, int], list[dict[str, Any]]] | None = None,
    extra_tools: Sequence[BaseTool] = (),
    iot_enabled: bool | None = None,
    extension_catalog: str = "",
    steward_store: StewardStore | None = None,
    user_memory_store: UserMemoryStore | None = None,
    on_memory_changed: Callable[[], None] | None = None,
) -> ToolRegistry:
    """Assemble the static, ordered `ToolRegistry` for the given caller role."""
    registry = ToolRegistry()
    if role is Role.ZAKO:
        return registry
    http_client = client or BlogV1Client()
    for tool in build_public_tools(
        http_client,
        role=role,
        iot_enabled=iot_enabled,
        semantic_search=semantic_search,
        extension_catalog=extension_catalog,
    ):
        registry.register(_spec_for_tool(tool, ALL_TOOL_ROLES))
    if role.is_authenticated:
        for tool in build_me_tools(
            http_client,
            extension_catalog=extension_catalog,
            user_memory_store=user_memory_store,
        ):
            registry.register(_spec_for_tool(tool, AUTH_ROLES))
    if role.is_admin:
        for tool in build_admin_tools(http_client):
            registry.register(_spec_for_tool(tool, ADMIN_ROLES))
        extra_names = {t.name for t in extra_tools}
        if steward_store is not None and "ops_memory" not in extra_names:
            from mcp_servers.blog.ops_tools import build_ops_memory_tool

            registry.register(
                _spec_for_tool(
                    build_ops_memory_tool(steward_store, on_changed=on_memory_changed),
                    ADMIN_ROLES,
                )
            )
    extra_roles = (
        ADMIN_ROLES
        if role.is_admin
        else (AUTH_ROLES if role.is_authenticated else ALL_TOOL_ROLES)
    )
    for tool in extra_tools:
        registry.register(_spec_for_tool(tool, extra_roles))
    return registry
