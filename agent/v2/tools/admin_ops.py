"""Admin operations & moderation tools (moderation, taxonomy, todos, and accounts)."""

from __future__ import annotations

import re
from typing import Any, Literal

from langchain_core.runnables import RunnableConfig
from langchain_core.tools import BaseTool, StructuredTool
from pydantic import BaseModel, Field, field_validator

from agent.v2.client import BlogV1Client
from agent.v2.tools.me import make_idempotency_key

_HEX6_RE = re.compile(r"^#[0-9a-fA-F]{6}$")
_HEX3_RE = re.compile(r"^#[0-9a-fA-F]{3}$")


def _normalize_hex_color(value: str) -> str:
    trimmed = value.strip()
    if not trimmed:
        return ""
    if _HEX6_RE.match(trimmed):
        return trimmed.lower()
    if _HEX3_RE.match(trimmed):
        r, g, b = trimmed[1], trimmed[2], trimmed[3]
        return f"#{r}{r}{g}{g}{b}{b}".lower()
    raise ValueError(
        "颜色必须为 #RRGGBB 十六进制色值"
        "（如 #d94f9a、#7b61a8、#4b8f81、#3975b8、#c98135、#c45858）。"
    )


class AdminModerateArgs(BaseModel):
    resource: Literal["comment", "guestbook", "quota_request", "support_case"] = Field(
        ..., description="comment/guestbook/quota_request/support_case。"
    )
    action: Literal["approve", "reject", "reply", "resolve", "reopen", "detail"] = Field(
        ..., description="approve/reject/detail/reply/resolve/reopen。"
    )
    ids: list[int] = Field(..., min_length=1, max_length=50, description="ID列表(工单/额度≤10)。")
    reason: str = Field(default="", description="驳回理由。")
    reply_text: str = Field(default="", description="工单回复。")


class AdminManageTaxonomyArgs(BaseModel):
    resource: Literal["category", "tag"]
    name: str = Field(default="", description="名称")
    target_id: int = Field(default=0, description=">0改")
    parent_id: int = Field(default=0, description="父ID")
    level: Literal["", "one", "two"] = Field(default="", description="tag级")
    color: str = Field(default="", description="#RRGGBB")

    @field_validator("color")
    @classmethod
    def _validate_color(cls, value: str) -> str:
        return _normalize_hex_color(value)


class AdminManageTodoArgs(BaseModel):
    action: Literal["create", "complete", "reopen", "reschedule"] = Field(
        ..., description="create/complete/reopen/reschedule。"
    )
    text: str = Field(default="", description="待办内容。")
    todo_id: int | None = Field(default=None, gt=0, description="单条ID。")
    ids: list[int] | None = Field(default=None, max_length=20, description="批量ID(≤20)。")
    due_date: str = Field(default="", description="YYYY-MM-DD。")


class AdminManageAccountArgs(BaseModel):
    user_id: int = Field(..., gt=0, description="用户ID。")
    action: Literal["unfreeze", "unmute", "notify", "reset_quota"] = Field(
        ..., description="unfreeze/unmute/notify/reset_quota。"
    )
    title: str = Field(default="", description="通知标题。")
    content: str = Field(default="", description="通知正文。")


async def _run_admin_moderate_quota(
    client: BlogV1Client,
    *,
    action: str,
    ids: list[int],
    reason: str,
    config: RunnableConfig | None,
) -> str:
    if action not in {"approve", "reject"}:
        return "额度申请仅支持 approve（批准并重置额度）或 reject（驳回）。"
    approved = action == "approve"
    results: list[str] = []
    for rid in ids:
        body = {"approved": approved, "reason": reason.strip() or None}
        res = await client.post(
            f"/api/v1/admin/quota-requests/{rid}/review",
            json_body=body,
            config=config,
            idempotency_key=make_idempotency_key(config, f"quota-{action}-{rid}", payload=body),
        )
        if not res.ok:
            results.append(f"- 申请 #{rid} 处理失败：{res.error_message}")
            continue
        data = res.data if isinstance(res.data, dict) else {}
        verb = "已批准并重置额度" if approved else "已驳回"
        who = data.get("name", data.get("user_id"))
        results.append(f"- 申请 #{rid}（用户「{who}」）：{verb}。")
    return "\n".join(results)


async def _run_admin_moderate_support(
    client: BlogV1Client,
    *,
    action: str,
    ids: list[int],
    reply_text: str,
    config: RunnableConfig | None,
) -> str:
    if action == "detail":
        res = await client.get(f"/api/v1/admin/support/cases/{ids[0]}", config=config)
        if not res.ok:
            return f"读取工单 #{ids[0]} 失败：{res.error_message}"
        from agent.v2.tools.me import _format_support_detail

        return _format_support_detail(res.data if isinstance(res.data, dict) else {})
    if action not in {"reply", "resolve", "approve", "reject", "reopen"}:
        return "客服工单仅支持 detail、reply、resolve、approve、reject 或 reopen。"
    results: list[str] = []
    for cid in ids:
        body: dict[str, Any] = {"action": action, "body": reply_text.strip() or None}
        res = await client.post(
            f"/api/v1/admin/support/cases/{cid}/action",
            json_body=body,
            config=config,
            idempotency_key=make_idempotency_key(config, f"sup-{action}-{cid}", payload=body),
        )
        if not res.ok:
            results.append(f"- 工单 #{cid} 操作失败：{res.error_message}")
        elif action == "approve":
            results.append(
                f"- 工单 #{cid} 已批准通过"
                "（若关联外部自动履约服务，结果将自动投递至申请人站内信箱）。"
            )
        elif action == "reject":
            results.append(f"- 工单 #{cid} 已驳回。")
        else:
            results.append(f"- 工单 #{cid} 已完成 `{action}` 操作。")
    return "\n".join(results)


async def _run_admin_moderate(
    client: BlogV1Client,
    *,
    resource: Literal["comment", "guestbook", "quota_request", "support_case"],
    action: Literal["approve", "reject", "reply", "resolve", "reopen", "detail"],
    ids: list[int],
    reason: str = "",
    reply_text: str = "",
    config: RunnableConfig | None = None,
) -> str:
    if resource in {"quota_request", "support_case"} and len(ids) > 10:
        return f"单次批量处理 {resource} 最多支持 10 条（当前 {len(ids)} 条），请分批核验后处理。"
    if resource == "quota_request":
        return await _run_admin_moderate_quota(
            client, action=action, ids=ids, reason=reason, config=config
        )
    if resource == "support_case":
        return await _run_admin_moderate_support(
            client, action=action, ids=ids, reply_text=reply_text or reason, config=config
        )
    if action not in {"approve", "reject"}:
        return f"{resource} 常规审核仅支持 approve 或 reject（删除请用 admin_delete_records）。"
    body = {"resource": resource, "action": action, "ids": ids, "reason": reason or None}
    res = await client.post(
        "/api/v1/admin/moderation/actions",
        json_body=body,
        config=config,
        idempotency_key=make_idempotency_key(config, f"mod-{action}", payload=body),
    )
    if not res.ok:
        return f"审核操作失败：{res.error_message}"
    affected = res.data.get("affected", 0) if isinstance(res.data, dict) else 0
    return f"已完成 {resource} `{action}` 审核操作，影响 {affected} 条记录。"


async def _run_admin_taxonomy(
    client: BlogV1Client,
    *,
    resource: Literal["category", "tag"],
    action: Literal["create", "update"] = "create",
    name: str = "",
    target_id: int = 0,
    parent_id: int = 0,
    level: Literal["", "one", "two"] = "",
    color: str = "",
    config: RunnableConfig | None = None,
) -> str:
    norm_color = _normalize_hex_color(color)
    payload: dict[str, Any] = {
        "name": name.strip() or None,
        "color": norm_color or None,
    }
    if action == "update":
        if target_id <= 0:
            return f"修改 {resource} 必须提供有效的 target_id。"
        if payload["name"] is None and payload["color"] is None:
            return f"修改 {resource} 至少需要提供名称或颜色。"
        if resource == "tag" and level in {"one", "two"}:
            payload["level"] = level
        idem = make_idempotency_key(
            config, f"tax-update-{resource}-{target_id}", payload=payload
        )
        res = await client.patch(
            f"/api/v1/admin/taxonomy/{resource}/{target_id}",
            json_body=payload,
            config=config,
            idempotency_key=idem,
        )
        if not res.ok:
            return f"修改 {resource} #{target_id} 失败：{res.error_message}"
        label = (res.data.get("name") if isinstance(res.data, dict) else None) or name
        color_note = f"，配色 {norm_color}" if norm_color else ""
        return f"已更新 {resource} #{target_id}「{label}」{color_note}。"

    if not name.strip():
        return f"新建 {resource} 必须提供名称。"
    payload["parent_id"] = parent_id if parent_id > 0 else None
    idem = make_idempotency_key(config, f"tax-create-{resource}", payload=payload)
    res = await client.post(
        f"/api/v1/admin/taxonomy/{resource}",
        json_body=payload,
        config=config,
        idempotency_key=idem,
    )
    if not res.ok:
        return f"创建 {resource} 失败：{res.error_message}"
    rid = res.data.get("id") if isinstance(res.data, dict) else None
    color_note = f"，配色 {norm_color}" if norm_color else ""
    return f"已创建 {resource}「{name.strip()}」（编号 #{rid}{color_note}）。"


async def _patch_admin_todos(
    client: BlogV1Client,
    *,
    action: Literal["complete", "reopen", "reschedule"],
    target_ids: list[int],
    patch_body: dict[str, Any],
    idem: str,
    config: RunnableConfig | None,
) -> str:
    if len(target_ids) == 1:
        tid = target_ids[0]
        res = await client.patch(
            f"/api/v1/admin/todos/{tid}",
            json_body=patch_body,
            config=config,
            idempotency_key=idem,
        )
        if not res.ok:
            return f"更新待办失败：{res.error_message}"
        return f"已更新待办 #{tid}（{action}）。"
    ok_ids: list[int] = []
    failures: list[str] = []
    for tid in target_ids:
        res = await client.patch(
            f"/api/v1/admin/todos/{tid}",
            json_body=patch_body,
            config=config,
            idempotency_key=make_idempotency_key(
                config, f"todo-{action}-{tid}", payload=patch_body
            ),
        )
        if res.ok:
            ok_ids.append(tid)
        else:
            failures.append(f"#{tid}: {res.error_message}")
    summary = f"已批量更新 {len(ok_ids)}/{len(target_ids)} 条待办（{action}，成功：{ok_ids}）。"
    return f"{summary}\n失败：{'；'.join(failures)}" if failures else summary


async def _run_admin_todo(
    client: BlogV1Client,
    *,
    action: Literal["create", "complete", "reopen", "reschedule"],
    text: str = "",
    todo_id: int | None = None,
    ids: list[int] | None = None,
    due_date: str = "",
    config: RunnableConfig | None = None,
) -> str:
    idem = make_idempotency_key(
        config,
        f"todo-{action}",
        payload={"text": text, "todo_id": todo_id, "ids": ids or [], "due_date": due_date},
    )
    if action == "create":
        res = await client.post(
            "/api/v1/admin/todos",
            json_body={"text": text, "due_date": due_date or None},
            config=config,
            idempotency_key=idem,
        )
        if not res.ok:
            return f"新建待办失败：{res.error_message}"
        tid = res.data.get("id") if isinstance(res.data, dict) else None
        return f"已新建待办 #{tid}：{text}" + (f"（截止 {due_date}）" if due_date else "")
    target_ids = list(dict.fromkeys(i for i in [*(ids or []), todo_id or 0] if i > 0))
    if not target_ids:
        return "更新待办状态或日期必须提供 todo_id 或 ids。"
    if len(target_ids) > 20:
        return "单次批量更新待办最多支持 20 条，请分批处理。"
    patch_body: dict[str, Any] = (
        {"done": action == "complete"}
        if action in {"complete", "reopen"}
        else {"due_date": due_date}
    )
    return await _patch_admin_todos(
        client,
        action=action,
        target_ids=target_ids,
        patch_body=patch_body,
        idem=idem,
        config=config,
    )


async def _run_admin_account(
    client: BlogV1Client,
    *,
    user_id: int,
    action: Literal["unfreeze", "unmute", "notify", "reset_quota"],
    role: str = "",
    duration_hours: int | None = None,
    title: str = "",
    content: str = "",
    config: RunnableConfig | None = None,
) -> str:
    body = {
        "action": action,
        "role": role or None,
        "duration_hours": duration_hours,
        "title": title or None,
        "content": content or None,
    }
    res = await client.post(
        f"/api/v1/admin/accounts/{user_id}/action",
        json_body=body,
        config=config,
        idempotency_key=make_idempotency_key(
            config, f"acct-{action}", payload={"user_id": user_id, **body}
        ),
    )
    if not res.ok:
        return f"账号操作失败：{res.error_message}"
    if action == "reset_quota":
        return f"已重置用户 #{user_id} 的对话额度，并发送站内通知提醒对方。"
    return f"已对用户 #{user_id} 完成 `{action}` 操作。"


def build_admin_ops_tools(client: BlogV1Client) -> list[BaseTool]:
    """Build admin moderation, taxonomy, todo, and account tools."""

    async def admin_moderate(
        resource: Literal["comment", "guestbook", "quota_request", "support_case"],
        action: Literal["approve", "reject", "reply", "resolve", "reopen", "detail"],
        ids: list[int],
        config: RunnableConfig,
        reason: str = "",
        reply_text: str = "",
    ) -> str:
        return await _run_admin_moderate(
            client,
            resource=resource,
            action=action,
            ids=ids,
            reason=reason,
            reply_text=reply_text,
            config=config,
        )

    async def admin_manage_taxonomy(
        resource: Literal["category", "tag"],
        config: RunnableConfig,
        name: str = "",
        target_id: int = 0,
        parent_id: int = 0,
        level: Literal["", "one", "two"] = "",
        color: str = "",
    ) -> str:
        return await _run_admin_taxonomy(
            client,
            resource=resource,
            action="update" if target_id > 0 else "create",
            name=name,
            target_id=target_id,
            parent_id=parent_id,
            level=level,
            color=color,
            config=config,
        )

    async def admin_manage_todo(
        action: Literal["create", "complete", "reopen", "reschedule"],
        config: RunnableConfig,
        text: str = "",
        todo_id: int | None = None,
        ids: list[int] | None = None,
        due_date: str = "",
    ) -> str:
        return await _run_admin_todo(
            client,
            action=action,
            text=text,
            todo_id=todo_id,
            ids=ids,
            due_date=due_date,
            config=config,
        )

    async def admin_manage_account(
        user_id: int,
        action: Literal["unfreeze", "unmute", "notify", "reset_quota"],
        config: RunnableConfig,
        title: str = "",
        content: str = "",
    ) -> str:
        return await _run_admin_account(
            client,
            user_id=user_id,
            action=action,
            role="",
            duration_hours=None,
            title=title,
            content=content,
            config=config,
        )

    return [
        StructuredTool.from_function(
            coroutine=admin_moderate,
            name="admin_moderate",
            description=(
                "审核评论/留言/额度申请，以及查看/回复/解决/重开客服工单"
                "（删除请用 admin_delete_records）。"
            ),
            args_schema=AdminModerateArgs,
        ),
        StructuredTool.from_function(
            coroutine=admin_manage_taxonomy,
            name="admin_manage_taxonomy",
            description="新建/修改分类标签及#RRGGBB配色。",
            args_schema=AdminManageTaxonomyArgs,
        ),
        StructuredTool.from_function(
            coroutine=admin_manage_todo,
            name="admin_manage_todo",
            description="管理博主待办：新建、完成、重开、改期（删除请用 admin_delete_records）。",
            args_schema=AdminManageTodoArgs,
        ),
        StructuredTool.from_function(
            coroutine=admin_manage_account,
            name="admin_manage_account",
            description=(
                "账号常规操作：解冻、解除禁言、重置额度、发站内通知"
                "（冻结、禁言与修改角色请用 admin_sanction_account）。"
            ),
            args_schema=AdminManageAccountArgs,
        ),
    ]
