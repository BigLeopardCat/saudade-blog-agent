"""Admin operations & moderation tools (moderation, taxonomy, todos, and accounts)."""

from __future__ import annotations

from typing import Any, Literal

from langchain_core.runnables import RunnableConfig
from langchain_core.tools import BaseTool, StructuredTool
from pydantic import BaseModel, Field

from agent.v2.client import BlogV1Client
from agent.v2.tools.me import make_idempotency_key


class AdminModerateArgs(BaseModel):
    resource: Literal["comment", "guestbook", "quota_request", "support_case"] = Field(
        ..., description="处理对象：comment/guestbook/quota_request/support_case。"
    )
    action: Literal["approve", "reject", "reply", "resolve", "reopen", "detail"] = Field(
        ...,
        description=(
            "动作：评论/留言/额度用 approve/reject；"
            "工单用 detail/reply/resolve/approve/reject/reopen。"
        ),
    )
    ids: list[int] = Field(..., min_length=1, description="记录编号列表。")
    reason: str = Field(default="", description="驳回理由或工单回复正文。")
    reply_text: str = Field(default="", description="support_case 回复正文。")


class AdminManageTaxonomyArgs(BaseModel):
    resource: Literal["category", "tag"] = Field(..., description="分类或标签。")
    name: str = Field(..., min_length=1, description="新建的分类或标签名称。")
    parent_id: int | None = Field(default=None, description="二级标签可选父标签 ID。")
    color: str = Field(default="", description="可选显示颜色。")


class AdminManageTodoArgs(BaseModel):
    action: Literal["create", "complete", "reopen", "reschedule"] = Field(
        ..., description="待办常规操作（删除请用 admin_delete_records）。"
    )
    text: str = Field(default="", description="create 时的待办内容。")
    todo_id: int | None = Field(default=None, description="单条操作时的待办编号。")
    due_date: str = Field(default="", description="截止日期 YYYY-MM-DD（空串清除）。")


class AdminManageAccountArgs(BaseModel):
    user_id: int = Field(..., gt=0, description="目标用户编号。")
    action: Literal["freeze", "unfreeze", "mute", "unmute", "notify", "reset_quota"] = Field(
        ...,
        description=(
            "账号管理操作：freeze/unfreeze/mute/unmute/notify/reset_quota"
            "（修改角色请用 admin_sanction_account）。"
        ),
    )
    duration_hours: int | None = Field(default=None, ge=1, description="mute 时的禁言小时数。")
    title: str = Field(default="", description="notify 时的通知标题。")
    content: str = Field(default="", description="notify 时的通知正文。")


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
    action: Literal["approve", "reject", "delete", "reply", "resolve", "reopen", "detail"],
    ids: list[int],
    reason: str = "",
    reply_text: str = "",
    config: RunnableConfig | None = None,
) -> str:
    if resource == "quota_request":
        return await _run_admin_moderate_quota(
            client, action=action, ids=ids, reason=reason, config=config
        )
    if resource == "support_case":
        return await _run_admin_moderate_support(
            client, action=action, ids=ids, reply_text=reply_text or reason, config=config
        )
    if action not in {"approve", "reject", "delete"}:
        return f"{resource} 仅支持 approve、reject 或 delete。"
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
    action: Literal["create", "delete"],
    name: str = "",
    target_id: int | None = None,
    parent_id: int | None = None,
    color: str = "",
    config: RunnableConfig | None = None,
) -> str:
    idem = make_idempotency_key(
        config,
        f"tax-{action}",
        payload={
            "resource": resource,
            "name": name,
            "target_id": target_id,
            "parent_id": parent_id,
            "color": color,
        },
    )
    if action == "create":
        res = await client.post(
            f"/api/v1/admin/taxonomy/{resource}",
            json_body={"name": name, "parent_id": parent_id, "color": color or None},
            config=config,
            idempotency_key=idem,
        )
        if not res.ok:
            return f"创建 {resource} 失败：{res.error_message}"
        rid = res.data.get("id") if isinstance(res.data, dict) else None
        return f"已创建 {resource}「{name}」（编号 #{rid}）。"
    if not target_id:
        return "删除分类或标签必须提供 target_id。"
    res = await client.delete(
        f"/api/v1/admin/taxonomy/{resource}/{target_id}", config=config, idempotency_key=idem
    )
    if not res.ok:
        return f"删除 {resource} 失败：{res.error_message}"
    return f"已删除 {resource} #{target_id}。"


async def _run_admin_todo(
    client: BlogV1Client,
    *,
    action: Literal["create", "complete", "reopen", "reschedule", "delete"],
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
    if action == "delete":
        target_ids = ids or ([todo_id] if todo_id else [])
        res = await client.delete(
            "/api/v1/admin/todos",
            json_body={"ids": target_ids},
            config=config,
            idempotency_key=idem,
        )
        if not res.ok:
            return f"删除待办失败：{res.error_message}"
        affected = res.data.get("affected", 0) if isinstance(res.data, dict) else 0
        return f"已删除 {affected} 项待办。"
    if not todo_id:
        return "更新待办状态或日期必须提供 todo_id。"
    patch_body: dict[str, Any] = {}
    if action == "complete":
        patch_body["done"] = True
    elif action == "reopen":
        patch_body["done"] = False
    elif action == "reschedule":
        patch_body["due_date"] = due_date
    res = await client.patch(
        f"/api/v1/admin/todos/{todo_id}",
        json_body=patch_body,
        config=config,
        idempotency_key=idem,
    )
    if not res.ok:
        return f"更新待办失败：{res.error_message}"
    return f"已更新待办 #{todo_id}（{action}）。"


async def _run_admin_account(
    client: BlogV1Client,
    *,
    user_id: int,
    action: Literal["freeze", "unfreeze", "mute", "unmute", "set_role", "notify", "reset_quota"],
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
        name: str,
        config: RunnableConfig,
        parent_id: int | None = None,
        color: str = "",
    ) -> str:
        return await _run_admin_taxonomy(
            client,
            resource=resource,
            action="create",
            name=name,
            target_id=None,
            parent_id=parent_id,
            color=color,
            config=config,
        )

    async def admin_manage_todo(
        action: Literal["create", "complete", "reopen", "reschedule"],
        config: RunnableConfig,
        text: str = "",
        todo_id: int | None = None,
        due_date: str = "",
    ) -> str:
        return await _run_admin_todo(
            client,
            action=action,
            text=text,
            todo_id=todo_id,
            ids=None,
            due_date=due_date,
            config=config,
        )

    async def admin_manage_account(
        user_id: int,
        action: Literal["freeze", "unfreeze", "mute", "unmute", "notify", "reset_quota"],
        config: RunnableConfig,
        duration_hours: int | None = None,
        title: str = "",
        content: str = "",
    ) -> str:
        return await _run_admin_account(
            client,
            user_id=user_id,
            action=action,
            role="",
            duration_hours=duration_hours,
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
            description="创建博客分类或标签（删除请用 admin_delete_records）。",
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
                "账号常规与风控操作：冻结、解冻、禁言、解除禁言、重置额度、发站内通知"
                "（修改角色请用 admin_sanction_account）。"
            ),
            args_schema=AdminManageAccountArgs,
        ),
    ]
