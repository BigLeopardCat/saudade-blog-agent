"""Three-tier static risk classification and HITL proposal formatting (ADR-0040 / ADR-0041).

Single-track static risk boundary (1 tool = 1 static risk tier):
- Tier 0 (read / transient UI / feedback card) executes immediately and in parallel.
- Tier 1 (routine reversible writes & admin ops) executes immediately with `Idempotency-Key`
  and a clear receipt.
- Tier 2 (permanent deletions, site-wide public broadcasts, account sanctions/role changes,
  quota-consuming image gen, hardware commands, and unknown external tools) MUST be declared
  as dedicated Tier 2 tools so `ToolRegistry.interrupt_map()` and LangChain's
  `HumanInTheLoopMiddleware(interrupt_on=...)` pause natively with zero static/dynamic gap.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from agent.v2.state import RiskTier

ApprovalPreset = Literal["strict", "balanced", "trust"]
ApprovalOverride = Literal["ask", "auto"]

VALID_APPROVAL_PRESETS: frozenset[str] = frozenset({"strict", "balanced", "trust"})

# Server-side immutable safety floor: these tools ALWAYS require explicit human confirmation
# and can NEVER be downgraded to auto-approve by user settings or session grants.
IMMUTABLE_CONFIRM_TOOLS: frozenset[str] = frozenset({
    "admin_delete_records",
    "admin_sanction_account",
    "admin_publish_announcement",
    "schedule_action",
    "generate_image",
    "iot_send_command",
})

# Tier 2 tools that are safe to relax when the user explicitly opts into `trust` preset,
# a per-tool `auto` override, or a single-session grant (e.g. multi-page inbox cleanup).
RELAXABLE_TIER2_TOOLS: frozenset[str] = frozenset({
    "my_delete_notifications",
    "my_delete_messages",
    "cancel_schedule",
    "admin_reply_comment",
    "ops_memory",
})

# Static baseline tier for every built-in v2 tool.
# Unknown tools fail closed to TIER_2_HIGH_WRITE so newly added write tools
# (including external MCP tools) cannot silently mutate state without policy review.
TOOL_BASE_TIER: dict[str, RiskTier] = {
    # Tier 0: read-only & transient browser UI actions
    "search_articles": RiskTier.TIER_0_READ,
    "read_article": RiskTier.TIER_0_READ,
    "browse_site": RiskTier.TIER_0_READ,
    "page_action": RiskTier.TIER_0_READ,
    "my_inbox": RiskTier.TIER_0_READ,
    "my_activity": RiskTier.TIER_0_READ,
    "admin_overview": RiskTier.TIER_0_READ,
    "admin_diagnostics": RiskTier.TIER_0_READ,
    "admin_report": RiskTier.TIER_0_READ,
    "admin_list": RiskTier.TIER_0_READ,
    "ops_daily_brief": RiskTier.TIER_0_READ,
    "ops_content_audit": RiskTier.TIER_0_READ,
    "ops_audit_log": RiskTier.TIER_0_READ,
    "ops_feedback_digest": RiskTier.TIER_0_READ,
    "ops_list_escalations": RiskTier.TIER_0_READ,
    "iot_list_devices": RiskTier.TIER_0_READ,
    "iot_device_telemetry": RiskTier.TIER_0_READ,
    # Tier 1 default (direct execution with Idempotency-Key)
    "my_action": RiskTier.TIER_1_LOW_WRITE,
    "my_support": RiskTier.TIER_1_LOW_WRITE,
    "request_operator_decision": RiskTier.TIER_1_LOW_WRITE,
    "admin_manage_article": RiskTier.TIER_1_LOW_WRITE,
    "admin_edit_article": RiskTier.TIER_1_LOW_WRITE,
    "admin_manage_talk": RiskTier.TIER_1_LOW_WRITE,
    "admin_moderate": RiskTier.TIER_1_LOW_WRITE,
    "admin_manage_taxonomy": RiskTier.TIER_1_LOW_WRITE,
    "admin_manage_todo": RiskTier.TIER_1_LOW_WRITE,
    "admin_manage_account": RiskTier.TIER_1_LOW_WRITE,
    "admin_manage_gallery": RiskTier.TIER_1_LOW_WRITE,
    "admin_image_generation": RiskTier.TIER_1_LOW_WRITE,
    "ops_proposals": RiskTier.TIER_1_LOW_WRITE,
    "ops_resolve_escalation": RiskTier.TIER_1_LOW_WRITE,
    "ops_upload_gallery_image": RiskTier.TIER_1_LOW_WRITE,
    "manage_schedule": RiskTier.TIER_1_LOW_WRITE,
    "iot_oled_display": RiskTier.TIER_1_LOW_WRITE,
    # Tier 2 always: destructive deletions / sanctions / site-wide broadcast / hardware-cmd
    "my_delete_notifications": RiskTier.TIER_2_HIGH_WRITE,
    "my_delete_messages": RiskTier.TIER_2_HIGH_WRITE,
    "admin_delete_records": RiskTier.TIER_2_HIGH_WRITE,
    "admin_sanction_account": RiskTier.TIER_2_HIGH_WRITE,
    "admin_publish_announcement": RiskTier.TIER_2_HIGH_WRITE,
    "admin_reply_comment": RiskTier.TIER_2_HIGH_WRITE,
    "ops_memory": RiskTier.TIER_2_HIGH_WRITE,
    "cancel_schedule": RiskTier.TIER_2_HIGH_WRITE,
    "schedule_action": RiskTier.TIER_2_HIGH_WRITE,
    "generate_image": RiskTier.TIER_2_HIGH_WRITE,
    "iot_send_command": RiskTier.TIER_2_HIGH_WRITE,
}

# Destructive / sanction verbs FORBIDDEN in any non-Tier-2 tool's Pydantic schema.
# Enforced as a fail-closed CI contract guard so no Tier 1 tool can silently expose a
# high-impact action that `HumanInTheLoopMiddleware`'s static `interrupt_on` map would miss.
FORBIDDEN_TIER1_ACTIONS: frozenset[str] = frozenset({
    "delete",
    "delete_notification",
    "delete_folder",
    "delete_images",
    "remove",
    "purge",
    "wipe",
    "destroy",
    "cancel",
    "revoke",
    "ban",
    "freeze",
    "mute",
    "set_role",
})

FORBIDDEN_TIER1_ACTION_PREFIXES: tuple[str, ...] = (
    "delete_",
    "remove_",
    "purge_",
    "wipe_",
    "destroy_",
    "cancel_",
    "revoke_",
    "ban_",
    "freeze_",
    "mute_",
)

_READ_ONLY_SUBACTIONS: dict[str, frozenset[str]] = {
    "manage_schedule": frozenset({"list"}),
    "my_support": frozenset({"list", "detail", "prompt_feedback"}),
    "admin_moderate": frozenset({"detail"}),
    "admin_image_generation": frozenset({"options", "list", "detail"}),
    "ops_memory": frozenset({"list"}),
    "ops_proposals": frozenset({"list"}),
    "ops_upload_gallery_image": frozenset({"check_ticket"}),
}


def is_immutable_confirm_tool(tool_name: str) -> bool:
    """Return True if a tool is locked to always-confirm (immutable floor or unknown tool)."""
    if tool_name in IMMUTABLE_CONFIRM_TOOLS:
        return True
    return tool_name not in TOOL_BASE_TIER


def is_relaxable_tool(tool_name: str) -> bool:
    """Return True if a known write tool may be relaxed to auto-approve by user policy."""
    base = TOOL_BASE_TIER.get(tool_name)
    if base is None or base is RiskTier.TIER_0_READ:
        return False
    return tool_name not in IMMUTABLE_CONFIRM_TOOLS


@dataclass(frozen=True)
class ApprovalPolicy:
    """Server-validated per-run HITL approval policy (preset, overrides, session allow)."""

    preset: ApprovalPreset = "balanced"
    overrides: tuple[tuple[str, ApprovalOverride], ...] = ()
    session_allow: frozenset[str] = frozenset()

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any] | None) -> ApprovalPolicy:
        """Parse and fail-closed clamp an untrusted/persisted policy payload."""
        if not isinstance(raw, Mapping):
            return cls()
        raw_preset = str(raw.get("preset") or "balanced").strip().lower()
        preset: ApprovalPreset = (
            raw_preset  # type: ignore[assignment]
            if raw_preset in VALID_APPROVAL_PRESETS
            else "balanced"
        )
        overrides_map: dict[str, ApprovalOverride] = {}
        raw_overrides = raw.get("overrides")
        if isinstance(raw_overrides, Mapping):
            for k, v in raw_overrides.items():
                tool = str(k).strip()
                mode = str(v).strip().lower()
                if tool not in TOOL_BASE_TIER or TOOL_BASE_TIER[tool] is RiskTier.TIER_0_READ:
                    continue
                if mode == "ask":
                    overrides_map[tool] = "ask"
                elif mode == "auto" and not is_immutable_confirm_tool(tool):
                    overrides_map[tool] = "auto"
        session_set: set[str] = set()
        raw_session = raw.get("session_allow")
        if isinstance(raw_session, (list, tuple, set, frozenset)):
            for item in raw_session:
                tool = str(item).strip()
                if is_relaxable_tool(tool):
                    session_set.add(tool)
        return cls(
            preset=preset,
            overrides=tuple(sorted(overrides_map.items())),
            session_allow=frozenset(session_set),
        )

    def override_for(self, tool_name: str) -> ApprovalOverride | None:
        for name, mode in self.overrides:
            if name == tool_name:
                return mode
        return None

    def to_dict(self) -> dict[str, Any]:
        return {
            "preset": self.preset,
            "overrides": dict(self.overrides),
            "session_allow": sorted(self.session_allow),
        }


def requires_confirmation(
    tool_name: str,
    args: Mapping[str, Any] | None = None,
    *,
    policy: ApprovalPolicy | None = None,
    strict_mode: bool = False,
) -> bool:
    """Evaluate whether a tool call requires human confirmation under `policy`.

    Enforces fail-closed precedence:
    1. Tier 0 reads & read-only sub-actions never interrupt.
    2. Unknown tools and `IMMUTABLE_CONFIRM_TOOLS` always interrupt (cannot be relaxed).
    3. Validated `session_allow` auto-approves relaxable tools for the current session.
    4. Per-tool `overrides` (`ask` / `auto`) override the preset for relaxable tools.
    5. Preset fallback: `strict` (or `strict_mode`) interrupts all writes; `balanced`
       interrupts Tier 2 only; `trust` auto-approves all non-immutable known tools.
    """
    base = TOOL_BASE_TIER.get(tool_name)
    if base is RiskTier.TIER_0_READ:
        return False
    params = args or {}
    action = str(params.get("action") or "").strip().lower()
    if base is not None and action in _READ_ONLY_SUBACTIONS.get(tool_name, frozenset()):
        return False
    if is_immutable_confirm_tool(tool_name):
        return True
    effective = policy if policy is not None else ApprovalPolicy()
    if tool_name in effective.session_allow:
        return False
    override = effective.override_for(tool_name)
    if override == "ask":
        return True
    if override == "auto":
        return False
    if strict_mode or effective.preset == "strict":
        return True
    if effective.preset == "trust":
        return False
    return base is RiskTier.TIER_2_HIGH_WRITE


def classify_risk(
    tool_name: str,
    args: Mapping[str, Any] | None = None,
    *,
    strict_mode: bool = False,
) -> RiskTier:
    """Classify a tool call into Tier 0, Tier 1, or Tier 2 on a single static risk track.

    High-impact / destructive writes are split into dedicated Tier 2 tools so this function
    matches `ToolRegistry.interrupt_map()` 1:1. `args` is inspected ONLY for read-only
    sub-action recognition (e.g. `manage_schedule(action='list')`) used by read deduplication.
    """
    base = TOOL_BASE_TIER.get(tool_name, RiskTier.TIER_2_HIGH_WRITE)
    if base is RiskTier.TIER_0_READ:
        return RiskTier.TIER_0_READ
    params = args or {}
    action = str(params.get("action") or "").strip().lower()
    if action in _READ_ONLY_SUBACTIONS.get(tool_name, frozenset()):
        return RiskTier.TIER_0_READ
    if strict_mode or base is RiskTier.TIER_2_HIGH_WRITE:
        return RiskTier.TIER_2_HIGH_WRITE
    return RiskTier.TIER_1_LOW_WRITE


@dataclass(frozen=True)
class ApprovalItem:
    call_id: str
    tool: str
    args: dict[str, Any]
    summary: str
    fields: tuple[dict[str, str], ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "call_id": self.call_id,
            "tool": self.tool,
            "args": self.args,
            "summary": self.summary,
            "fields": list(self.fields),
        }


@dataclass(frozen=True)
class ApprovalProposal:
    """Payload passed to LangGraph `interrupt()` and forwarded to frontend confirmation card."""

    title: str
    items: tuple[ApprovalItem, ...]
    proposal_id: str = ""

    def to_dict(self) -> dict[str, Any]:
        tool_names = list(dict.fromkeys(item.tool for item in self.items if item.tool))
        relaxable = [t for t in tool_names if is_relaxable_tool(t)]
        return {
            "kind": "hitl_approval",
            "proposal_id": self.proposal_id,
            "title": self.title,
            "items": [item.to_dict() for item in self.items],
            "tools": tool_names,
            "relaxable_tools": relaxable,
            "all_relaxable": bool(tool_names) and len(relaxable) == len(tool_names),
        }


def compute_proposal_id(items: Sequence[ApprovalItem]) -> str:
    """Derive a stable proposal identifier bound to the ordered `(tool, args)` payload.

    Excludes provider/synthetic `call_id` so live SSE interrupts (where LangChain's
    `ActionRequest` omits `id`) and post-reload `/tasks/confirmation` lookups always
    compute the exact same `proposal_id`.
    """
    canonical = json.dumps(
        [
            {"tool": item.tool, "args": item.args}
            for item in items
        ],
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    return f"prop_{hashlib.sha256(canonical.encode('utf-8')).hexdigest()[:16]}"


_TOOL_TITLES: dict[str, str] = {
    "admin_manage_article": "文章管理",
    "admin_edit_article": "文章编辑",
    "admin_manage_talk": "说说管理",
    "admin_moderate": "内容审核",
    "admin_manage_taxonomy": "分类标签管理",
    "admin_publish_announcement": "发布全站公告",
    "admin_reply_comment": "公开回复读者评论",
    "admin_delete_records": "永久删除记录",
    "admin_sanction_account": "账号风控与角色调整",
    "admin_manage_todo": "待办事项管理",
    "admin_manage_account": "账号权限管理",
    "admin_manage_gallery": "图库相册管理",
    "ops_upload_gallery_image": "上传图片到博客图库",
    "admin_image_generation": "AI 生图管理",
    "my_action": "个人操作",
    "my_delete_notifications": "删除本人通知",
    "my_delete_messages": "删除本人站内信",
    "my_support": "客服与工单",
    "request_operator_decision": "向运营官发起异步协作",
    "ops_memory": "运营记忆与限时口径",
    "ops_proposals": "运营改进提案",
    "ops_resolve_escalation": "审批异步升级申请",
    "manage_schedule": "定时任务",
    "schedule_action": "创建定时执行动作",
    "cancel_schedule": "永久取消定时任务",
    "generate_image": "AI 绘图",
    "iot_oled_display": "更新设备 OLED 屏幕",
    "iot_send_command": "下发设备硬件指令",
}

_ACTION_LABELS: dict[tuple[str, str], str] = {
    ("admin_manage_article", "publish"): "公开发布文章",
    ("admin_manage_article", "unpublish"): "设为私密隐藏",
    ("admin_manage_article", "pin"): "置顶文章",
    ("admin_manage_article", "unpin"): "取消置顶",
    ("admin_manage_article", "set_tags"): "更新文章标签",
    ("admin_manage_article", "delete"): "永久删除文章",
    ("admin_edit_article", "create_draft"): "新建文章草稿",
    ("admin_edit_article", "update_article"): "更新文章内容",
    ("admin_manage_talk", "create"): "发布说说",
    ("admin_manage_talk", "update"): "修改说说",
    ("admin_moderate", "approve"): "审核通过",
    ("admin_moderate", "reject"): "审核驳回",
    ("admin_moderate", "delete"): "删除记录",
    ("admin_manage_taxonomy", "create"): "新建分类或标签",
    ("admin_manage_taxonomy", "update"): "修改分类或标签",
    ("admin_manage_taxonomy", "delete"): "删除分类或标签",
    ("admin_manage_todo", "create"): "新建待办",
    ("admin_manage_todo", "complete"): "完成待办",
    ("admin_manage_todo", "reopen"): "重开待办",
    ("admin_manage_todo", "reschedule"): "修改截止日期",
    ("admin_manage_todo", "delete"): "删除待办",
    ("admin_manage_account", "freeze"): "冻结账号",
    ("admin_manage_account", "unfreeze"): "解冻账号",
    ("admin_manage_account", "mute"): "禁言账号",
    ("admin_manage_account", "unmute"): "解除禁言",
    ("admin_manage_account", "set_role"): "调整账号角色",
    ("admin_manage_account", "notify"): "发送站内通知",
    ("admin_manage_account", "reset_quota"): "重置对话额度",
    ("admin_manage_gallery", "create_folder"): "新建相册目录",
    ("admin_manage_gallery", "delete_folder"): "删除空相册目录",
    ("admin_manage_gallery", "move"): "移动图库图片",
    ("admin_manage_gallery", "favorite"): "更新图库收藏",
    ("admin_manage_gallery", "update_metadata"): "更新图片信息",
    ("admin_manage_gallery", "set_article_cover"): "设置文章封面",
    ("admin_manage_gallery", "delete_images"): "删除图库图片",
    ("admin_sanction_account", "freeze"): "冻结账号",
    ("admin_sanction_account", "mute"): "禁言账号",
    ("admin_sanction_account", "set_role"): "调整账号角色",
    ("admin_publish_announcement", ""): "发布全站公告",
    ("admin_reply_comment", ""): "公开回复读者评论",
    ("admin_delete_records", ""): "永久删除",
    ("my_delete_notifications", ""): "删除本人通知",
    ("my_delete_messages", ""): "删除本人站内信",
    ("cancel_schedule", ""): "永久取消定时任务",
    ("schedule_action", ""): "创建定时执行动作",
    ("my_action", "delete_notification"): "删除通知",
    ("manage_schedule", "create"): "新建定时任务",
    ("manage_schedule", "pause"): "暂停定时任务",
    ("manage_schedule", "resume"): "恢复定时任务",
    ("manage_schedule", "cancel"): "取消定时任务",
    ("manage_schedule", "delete"): "删除定时任务",
    ("manage_schedule", "trigger"): "立即试跑定时任务",
}

_RESOURCE_LABELS: dict[str, str] = {
    "article": "文章",
    "talk": "说说",
    "comment": "评论",
    "guestbook": "河灯留言",
    "quota_request": "额度申请",
    "support_case": "客服工单",
    "category": "分类",
    "tag": "标签",
    "todo": "待办",
    "announcement": "公告",
    "gallery_folder": "相册目录",
    "gallery_image": "图库图片",
}

_ROLE_LABELS: dict[str, str] = {
    "user": "普通用户",
    "zako": "受限访客（zako）",
    "admin": "管理员",
}

_RISK_HINTS: dict[tuple[str, str], str] = {
    ("admin_manage_article", "publish"): "发布后所有访客均可阅读，并同步检索索引",
    ("admin_manage_article", "unpublish"): "设私后访客将无法查看对应文章",
    ("admin_manage_article", "delete"): "文章将永久删除且不可恢复",
    ("admin_edit_article", "create_draft"): "将保存为非公开草稿，不会自动向访客发布",
    ("admin_edit_article", "update_article"): (
        "将覆盖目标文章对应字段；若文章已公开会同步更新检索索引"
    ),
    ("admin_moderate", "delete"): "对应审核记录将被删除",
    ("admin_manage_taxonomy", "delete"): "删除后将解除与已有文章的关联",
    ("admin_manage_todo", "delete"): "待办删除后不可恢复",
    ("admin_manage_account", "freeze"): "冻结后该账号无法登录与交互",
    ("admin_manage_account", "mute"): "禁言期间无法发表评论或留言",
    ("admin_manage_account", "set_role"): "将即时变更该账号的后台访问权限",
    ("admin_manage_gallery", "delete_folder"): "仅允许删除空目录；含图片或子目录时会自动拒绝",
    ("admin_manage_gallery", "delete_images"): (
        "若图片正被文章、评论或头像引用将自动拦截；未引用图片将从图库与存储中永久移除"
    ),
    ("admin_manage_gallery", "move"): "将批量调整所选图片所属相册目录，URL 与文章引用保持不变",
    ("admin_publish_announcement", ""): "将在全站展示该公告",
    ("admin_reply_comment", ""): "将以站长身份在文章评论区公开发布并通知读者",
    ("admin_delete_records", ""): "目标记录将被永久删除且不可恢复",
    ("admin_sanction_account", "freeze"): "冻结后该账号无法登录与交互",
    ("admin_sanction_account", "mute"): "禁言期间无法发表评论或留言",
    ("admin_sanction_account", "set_role"): "将即时变更该账号的后台访问权限",
    ("my_delete_notifications", ""): "将永久删除所选本人通知副本（默认保护已标重要条目）",
    ("my_delete_messages", ""): (
        "将永久删除所选本人站内信副本（对方副本保留，默认保护已标重要信件）"
    ),
    ("cancel_schedule", ""): "取消后该定时任务将被永久移除，不再触发",
    ("schedule_action", ""): "确认后将在指定时间自动执行该站点写操作并推送执行回执",
    ("generate_image", ""): "将消耗绘图配额生成图片",
    ("manage_schedule", "create"): "将按 Cron 周期持久化执行，并通过站内通知推送提醒或只读简报",
    ("manage_schedule", "cancel"): "取消后该定时任务将被永久移除，不再触发",
    ("manage_schedule", "trigger"): "将立即在后台执行一次该任务并推送站内通知",
    ("iot_send_command", ""): "将向真实物联网设备下发硬件指令",
}


def _format_id_list(values: Sequence[Any], unit: str) -> str:
    ids = [f"#{v}" for v in values]
    preview = "、".join(ids[:8])
    if len(ids) > 8:
        preview += f" 等共 {len(ids)} {unit}"
    elif len(ids) > 1:
        preview += f"（共 {len(ids)} {unit}）"
    return preview


def _format_scalar(val: Any) -> str:
    if isinstance(val, list | tuple):
        return "、".join(str(x) for x in val[:8]) + (f" 等 {len(val)} 项" if len(val) > 8 else "")
    text = str(val).strip()
    return text if len(text) <= 120 else text[:117] + "..."


_TARGET_ID_SPECS: tuple[tuple[str, str, str, str], ...] = (
    ("user_id", "目标用户", "用户 #", ""),
    ("device_id", "目标设备", "", ""),
    ("target_id", "对象编号", "#", ""),
    ("todo_id", "对象编号", "待办 #", ""),
    ("article_id", "文章编号", "文章 #", ""),
    ("image_id", "图片编号", "图片 #", ""),
    ("folder_id", "目录编号", "目录 #", ""),
    ("schedule_id", "任务编号", "", ""),
    ("notification_id", "通知编号", "通知 #", ""),
    ("comment_id", "评论编号", "评论 #", ""),
    ("announcement_id", "公告编号", "公告 #", ""),
    ("job_id", "任务编号", "任务 #", ""),
)

_DETAIL_KEYS: tuple[tuple[str, str], ...] = (
    ("command_type", "指令类型"),
    ("pin", "引脚号"),
    ("state", "电平状态"),
    ("duration", "持续时间"),
    ("title", "标题"),
    ("display_name", "图片名称"),
    ("description", "摘要"),
    ("name", "名称"),
    ("tags", "标签"),
    ("role", "目标角色"),
    ("duration_hours", "时长"),
    ("reason", "原因"),
    ("content", "内容"),
    ("text", "内容"),
    ("prompt", "画面描述"),
    ("task_prompt", "执行内容"),
    ("action_kind", "执行动作"),
    ("run_at", "一次性时间"),
    ("cron", "执行周期"),
    ("older_than_days", "天数阈值"),
    ("include_unread", "含未读通知"),
    ("kind", "分类"),
    ("key", "键名"),
    ("ttl_hours", "有效时长(小时)"),
)


def _extract_target_field(
    args: Mapping[str, Any],
    resource: str,
) -> tuple[str, dict[str, str] | None]:
    article_ids = args.get("article_ids")
    if (
        isinstance(article_ids, Sequence)
        and not isinstance(article_ids, str | bytes)
        and article_ids
    ):
        desc = _format_id_list(article_ids, "篇")
        return desc, {"label": "文章编号", "value": desc}
    image_ids = args.get("image_ids")
    if isinstance(image_ids, Sequence) and not isinstance(image_ids, str | bytes) and image_ids:
        desc = _format_id_list(image_ids, "张")
        return desc, {"label": "图片编号", "value": desc}
    ids = args.get("ids")
    if isinstance(ids, Sequence) and not isinstance(ids, str | bytes) and ids:
        desc = _format_id_list(ids, "条" if resource else "项")
        return desc, {"label": "对象编号", "value": desc}
    for key, label, prefix, _unit in _TARGET_ID_SPECS:
        if args.get(key) is not None:
            desc = f"{prefix}{args[key]}"
            return desc, {"label": label, "value": desc}
    return "", None


def _append_detail_fields(
    args: Mapping[str, Any],
    fields: list[dict[str, str]],
    target_desc: str,
) -> str:
    for key, label in _DETAIL_KEYS:
        val = args.get(key)
        if val is None or val == "" or val == []:
            continue
        if key == "role":
            rendered = _ROLE_LABELS.get(str(val).strip().lower(), str(val))
        elif key == "duration_hours":
            rendered = f"{val} 小时"
        else:
            rendered = _format_scalar(val)
        fields.append({"label": label, "value": rendered})
        if not target_desc and key in {"title", "name", "text", "prompt"}:
            target_desc = rendered
    return target_desc


def _build_item_presentation(
    tool_name: str,
    args: Mapping[str, Any],
) -> tuple[str, str, tuple[dict[str, str], ...]]:
    """Return `(short_title, summary, structured_fields)` in natural Chinese."""
    action = str(args.get("action") or "").strip().lower()
    resource = _RESOURCE_LABELS.get(str(args.get("resource") or "").strip().lower(), "")
    op_label = _ACTION_LABELS.get((tool_name, action)) or (
        _TOOL_TITLES.get(tool_name) or f"外部工具（{tool_name}）"
    )
    if tool_name == "admin_publish_announcement" and args.get("announcement_id") is not None:
        op_label = "更新全站公告"
    if resource and tool_name in {
        "admin_moderate",
        "admin_manage_taxonomy",
        "admin_delete_records",
    }:
        verb = op_label.removesuffix("记录").removesuffix("分类或标签")
        op_label = f"{verb}{resource}"

    fields: list[dict[str, str]] = [{"label": "操作", "value": op_label}]
    target_desc, target_field = _extract_target_field(args, resource)
    if target_field is not None:
        fields.append(target_field)
    target_desc = _append_detail_fields(args, fields, target_desc)

    if len(fields) == 1:
        extra_pairs = [
            f"{k}={_format_scalar(v)}"
            for k, v in args.items()
            if k not in {"action", "resource"} and v is not None and v != "" and v != []
        ]
        if extra_pairs:
            fields.append({"label": "参数", "value": "；".join(extra_pairs[:4])})

    hint = _RISK_HINTS.get((tool_name, action)) or _RISK_HINTS.get((tool_name, ""))
    if hint:
        fields.append({"label": "影响说明", "value": hint})

    summary = f"{op_label}：{target_desc}" if target_desc else op_label
    return f"请确认：{op_label}", summary, tuple(fields)


def build_proposal(tool_calls: Sequence[Mapping[str, Any]]) -> ApprovalProposal:
    """Create a concise, human-readable confirmation card payload for Tier 2 calls."""
    items_list: list[ApprovalItem] = []
    first_title = "请确认执行高影响操作"
    for idx, call in enumerate(tool_calls):
        tool_name = str(call.get("name") or "")
        args = dict(call.get("args") or {})
        short_title, summary, fields = _build_item_presentation(tool_name, args)
        if idx == 0:
            first_title = short_title
        items_list.append(
            ApprovalItem(
                call_id=str(call.get("id") or ""),
                tool=tool_name,
                args=args,
                summary=summary,
                fields=fields,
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
