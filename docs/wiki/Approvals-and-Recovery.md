# 单轨静态 HITL 确认卡、可配置审批与异常恢复

Saudade Agent v2.2 使用 **LangGraph 原生 `interrupt()` / `Command(resume=...)`** 实现人机协同审批，配合宿主侧标准 HTTP `Idempotency-Key` 与可配置用户审批策略，在效率与不可突破的安全底线间取得平衡。

## 1. 单轨静态风险分级与用户级审批策略

- **Tier 0（只读与前端交互）**：文章搜索、原文精读、站点概览、图库查看、主机诊断、定时任务列表等并行直出，永不弹卡。
- **Tier 1（常规可逆写）**：收藏、标已读、待办增改、文章草稿/局部润色/上下架与置顶、说说发布更新、评论/留言审核通过或驳回、新建/修改分类标签与配色、图库整理与设封面、日常定时提醒/巡检管理（`manage_schedule`）等携带确定性 `Idempotency-Key` 直接执行并回报结果。
- **Tier 2（高影响/不可逆写）**：永久删除记录或通知（`admin_delete_records` / `my_delete_notifications`）、冻结/禁言/改角色（`admin_sanction_account`）、发布或修改全站公告（`admin_publish_announcement`）、公开回复评论（`admin_reply_comment`）、付费 AI 生图（`generate_image`）、运营记忆写入（`ops_memory`）、定时执行写任务（`schedule_action`）、永久取消定时任务（`cancel_schedule`）、IoT 硬件指令及所有未知外部 MCP 工具（Fail-Closed），默认弹出中文确认卡。
- **用户级可配置档位（`/api/v1/me/chat-preferences`）**：用户可在对话窗口左下角「设置」中按角色切换 `strict`（Tier 1 亦确认）/ `standard`（默认）/ `trust`（仅放宽少量低危可逆 Tier 2），但高危底线工具集合 **`safety_floor`**（永久删除、账号风控、全站公告、付费生图、硬件指令与 `schedule_action`）由双端强制锁定，任何设置都无法绕过确认。

![公告确认卡：核对标题、影响和正文后批准或取消](assets/chat-confirmation.png)

## 2. 批准、参数审校与取消

确认卡结构化展示**操作名称、目标编号（文章/图片/目录/用户/任务）、关键参数摘要与影响说明**。

- **确认执行**：调用 `POST /api/v1/chat/runs/{run_id}/resume`（`decision: "approve"`），校验当前挂起的 `proposal_id` 后恢复同一 `thread_id` 的 LangGraph 检查点并执行写入。
- **编辑后执行（`edit`）**：仅允许单动作审批微调文案类字段，所有锁定目标/权限/调度字段（`id`/`ids`/`action`/`action_kind`/`cron`/`run_at` 等）由服务端强制校验防篡改。
- **取消操作**：调用 `POST /api/v1/chat/runs/{run_id}/resume`（`decision: "reject"`），不会向宿主发出任何写请求，模型收到拒绝反馈后自然收尾或按新要求调整。
- **混合批次保护**：当模型同一轮同时发出只读查询与高风险写操作时，先由 `tools` 节点完成只读读取，再由 `HumanInTheLoopMiddleware` 单独拦截写操作，绝不泄露未批准写入。

## 3. 多标签同步、刷新恢复与幂等保护

- **跨标签实时同步**：同一用户在多个浏览器窗口打开对话时，任意窗口完成审批会经 `BroadcastChannel` 广播 `proposal_resolved`，其余窗口立即锁定并结算卡片，刷新后也不复活。
- **断线续传与刷新不丢卡**：SSE 事件流持久化于 `agent_run_event` 并支持 `Last-Event-ID` 续传；刷新页面后经 `POST /tasks/confirmation` 从 `AsyncPostgresSaver` 恢复仍有效的挂起确认卡。
- **跳过卡片直接发新消息**：若用户未点击确认卡而是直接发起新对话，v2 会在新回合自动闭环上次悬空的 `tool_calls`（防上游 HTTP 400 死锁），并使旧卡片失效；重复点击已处理卡片也会被安全短路。
- **确定性 `Idempotency-Key`**：写工具基于 `(thread_id, checkpoint_id, step, action, canonical_payload)` 生成 SHA-256 幂等键，由主站 `api_idempotency_key` 表（7 天 TTL 自动清理）保证网络重试绝不重复落库。
- **取消边界**：取消只能阻止尚未派发的操作，不能撤销主站已经提交的事务；需要回退已提交状态时，请发起新的反向操作。

详细安全契约见 [身份、权限与写入确认](../identity-and-permissions.md)、[Runs API 与 SSE 协议](../chat-stream-protocol.md) 与 [排障指南](../troubleshooting.md)。
