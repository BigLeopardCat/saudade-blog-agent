"""Three-tier risk classification and HITL proposal formatting (ADR-0040).

Routing inspects both static tool risk declarations and runtime arguments so that:
- Tier 0 (read / transient UI) executes immediately and in parallel.
- Tier 1 (low-risk reversible writes) executes immediately with clear receipt.
- Tier 2 (destructive, batch > 1, public broadcast, account/role, quota/scheduled)
  pauses via native LangGraph `interrupt()` for explicit user approval.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from agent.v2.state import RiskTier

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
    "admin_list": RiskTier.TIER_0_READ,
    # Tier 1 default (may dynamically escalate to Tier 2 based on args)
    "my_action": RiskTier.TIER_1_LOW_WRITE,
    "admin_manage_article": RiskTier.TIER_1_LOW_WRITE,
    "admin_manage_taxonomy": RiskTier.TIER_1_LOW_WRITE,
    "admin_manage_todo": RiskTier.TIER_1_LOW_WRITE,
    # Tier 2 always: moderation/broadcast/account/scheduling/image-gen
    "admin_moderate": RiskTier.TIER_2_HIGH_WRITE,
    "admin_manage_announcement": RiskTier.TIER_2_HIGH_WRITE,
    "admin_manage_account": RiskTier.TIER_2_HIGH_WRITE,
    "manage_schedule": RiskTier.TIER_2_HIGH_WRITE,
    "generate_image": RiskTier.TIER_2_HIGH_WRITE,
}

_DESTRUCTIVE_ACTIONS = frozenset({
    "delete",
    "delete_notification",
    "publish",
    "unpublish",
    "freeze",
    "unfreeze",
    "mute",
    "unmute",
    "set_role",
    "notify",
})

_BATCH_LIST_KEYS = ("ids", "article_ids", "target_ids")


def classify_risk(
    tool_name: str,
    args: Mapping[str, Any] | None = None,
    *,
    strict_mode: bool = False,
) -> RiskTier:
    """Classify a concrete tool call into Tier 0, Tier 1, or Tier 2."""
    base = TOOL_BASE_TIER.get(tool_name, RiskTier.TIER_2_HIGH_WRITE)
    if base is RiskTier.TIER_0_READ:
        return RiskTier.TIER_0_READ
    if strict_mode or base is RiskTier.TIER_2_HIGH_WRITE:
        return RiskTier.TIER_2_HIGH_WRITE

    params = args or {}
    action = str(params.get("action") or "").strip().lower()
    if action in _DESTRUCTIVE_ACTIONS:
        return RiskTier.TIER_2_HIGH_WRITE

    for key in _BATCH_LIST_KEYS:
        value = params.get(key)
        if isinstance(value, Sequence) and not isinstance(value, str | bytes) and len(value) > 1:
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

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": "hitl_approval",
            "title": self.title,
            "items": [item.to_dict() for item in self.items],
        }


_TOOL_TITLES: dict[str, str] = {
    "admin_manage_article": "文章管理",
    "admin_moderate": "内容审核",
    "admin_manage_taxonomy": "分类标签管理",
    "admin_manage_announcement": "公告管理",
    "admin_manage_todo": "待办事项管理",
    "admin_manage_account": "账号权限管理",
    "my_action": "个人操作",
    "manage_schedule": "定时任务",
    "generate_image": "AI 绘图",
}

_ACTION_LABELS: dict[tuple[str, str], str] = {
    ("admin_manage_article", "publish"): "公开发布文章",
    ("admin_manage_article", "unpublish"): "设为私密隐藏",
    ("admin_manage_article", "pin"): "置顶文章",
    ("admin_manage_article", "unpin"): "取消置顶",
    ("admin_manage_article", "set_tags"): "更新文章标签",
    ("admin_manage_article", "delete"): "永久删除文章",
    ("admin_moderate", "approve"): "审核通过",
    ("admin_moderate", "reject"): "审核驳回",
    ("admin_moderate", "delete"): "删除记录",
    ("admin_manage_taxonomy", "create"): "新建分类或标签",
    ("admin_manage_taxonomy", "delete"): "删除分类或标签",
    ("admin_manage_announcement", "create"): "发布全站公告",
    ("admin_manage_announcement", "delete"): "删除公告",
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
    ("my_action", "delete_notification"): "删除通知",
    ("manage_schedule", "create"): "新建定时任务",
    ("manage_schedule", "pause"): "暂停定时任务",
    ("manage_schedule", "resume"): "恢复定时任务",
    ("manage_schedule", "delete"): "删除定时任务",
}

_RESOURCE_LABELS: dict[str, str] = {
    "comment": "评论",
    "guestbook": "河灯留言",
    "category": "分类",
    "tag": "标签",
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
    ("admin_moderate", "delete"): "对应审核记录将被删除",
    ("admin_manage_taxonomy", "delete"): "删除后将解除与已有文章的关联",
    ("admin_manage_announcement", "create"): "将在全站展示该公告",
    ("admin_manage_announcement", "delete"): "公告删除后不可恢复",
    ("admin_manage_todo", "delete"): "待办删除后不可恢复",
    ("admin_manage_account", "freeze"): "冻结后该账号无法登录与交互",
    ("admin_manage_account", "mute"): "禁言期间无法发表评论或留言",
    ("admin_manage_account", "set_role"): "将即时变更该账号的后台访问权限",
    ("generate_image", ""): "将消耗绘图配额生成图片",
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


def _build_item_presentation(
    tool_name: str,
    args: Mapping[str, Any],
) -> tuple[str, str, tuple[dict[str, str], ...]]:
    """Return `(short_title, summary, structured_fields)` in natural Chinese."""
    action = str(args.get("action") or "").strip().lower()
    resource = _RESOURCE_LABELS.get(str(args.get("resource") or "").strip().lower(), "")
    op_label = _ACTION_LABELS.get((tool_name, action)) or (
        _TOOL_TITLES.get(tool_name)
        or f"外部工具（{tool_name}）"
    )
    if resource and (tool_name in {"admin_moderate", "admin_manage_taxonomy"}):
        verb = op_label.removesuffix("记录").removesuffix("分类或标签")
        op_label = f"{verb}{resource}"

    fields: list[dict[str, str]] = [{"label": "操作", "value": op_label}]
    target_desc = ""

    article_ids = args.get("article_ids")
    ids = args.get("ids")
    if (
        isinstance(article_ids, Sequence)
        and not isinstance(article_ids, str | bytes)
        and article_ids
    ):
        target_desc = _format_id_list(article_ids, "篇")
        fields.append({"label": "文章编号", "value": target_desc})
    elif isinstance(ids, Sequence) and not isinstance(ids, str | bytes) and ids:
        unit = "条" if resource else "项"
        target_desc = _format_id_list(ids, unit)
        fields.append({"label": "对象编号", "value": target_desc})
    elif args.get("user_id") is not None:
        target_desc = f"用户 #{args['user_id']}"
        fields.append({"label": "目标用户", "value": target_desc})
    elif args.get("target_id") is not None:
        target_desc = f"#{args['target_id']}"
        fields.append({"label": "对象编号", "value": target_desc})
    elif args.get("todo_id") is not None:
        target_desc = f"待办 #{args['todo_id']}"
        fields.append({"label": "对象编号", "value": target_desc})
    elif args.get("article_id") is not None:
        target_desc = f"文章 #{args['article_id']}"
        fields.append({"label": "文章编号", "value": target_desc})
    elif args.get("notification_id") is not None:
        target_desc = f"通知 #{args['notification_id']}"
        fields.append({"label": "通知编号", "value": target_desc})
    elif args.get("job_id") is not None:
        target_desc = f"任务 #{args['job_id']}"
        fields.append({"label": "任务编号", "value": target_desc})

    detail_keys: tuple[tuple[str, str], ...] = (
        ("title", "标题"),
        ("name", "名称"),
        ("tags", "标签"),
        ("role", "目标角色"),
        ("duration_hours", "时长"),
        ("reason", "原因"),
        ("content", "内容"),
        ("text", "内容"),
        ("prompt", "画面描述"),
        ("cron", "执行周期"),
    )
    for key, label in detail_keys:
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
    short_title = f"请确认：{op_label}"
    return short_title, summary, tuple(fields)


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
    return ApprovalProposal(title=title, items=items)
