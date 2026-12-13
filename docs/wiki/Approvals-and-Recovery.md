# 三级 HITL 确认卡、幂等防重与异常恢复

Saudade Agent v2 使用 **LangGraph 原生 `interrupt()` / `Command(resume=...)`** 实现人机协同审批，配合宿主侧标准 HTTP `Idempotency-Key` 消除重复写入风险。

## 1. 三级风险分流

- **Tier 0（只读与前端交互）**：文章搜索、精读、站点概览、图库查看、主机诊断、定时任务列表等并行直出，不弹卡片。
- **Tier 1（低风险可逆写）**：收藏、标已读、待办增改、单篇置顶/改标签、新建分类标签/相册目录、单张图片移动/改名/设封面等携带确定性 `Idempotency-Key` 直接执行并回报结果。
- **Tier 2（高影响写操作）**：删除文章/图片/目录、批量变更（>1 项）、文章草稿创建与正文更新、公开发布/下架、评论留言审核、公告发布/删除、账号冻结/禁言/改角色、定时任务创建/变更/试跑、IoT 硬件指令及所有未知外部 MCP 工具（Fail-Closed），均先路由至 `approval` 节点暂停并弹出中文确认卡。

![公告确认卡：核对标题、影响和正文后批准或取消](assets/chat-confirmation.png)

## 2. 批准前核对什么

确认卡结构化展示**操作名称、目标编号（文章/图片/目录/用户/任务）、关键参数摘要与影响说明**。

- **确认执行**：调用 `/api/v1/chat/approval`（`decision: "approve"`），恢复同一 `thread_id` 的 LangGraph 检查点，仅执行经批准的工具调用并回报真实业务结果。
- **取消操作**：调用 `/api/v1/chat/approval`（`decision: "reject"`），不会向宿主发出任何写请求，模型收到拒绝反馈后自然结束或按你的新要求调整方案。
- **混合批次保护**：当模型同一轮同时发出只读查询与高风险写操作时，先由 `tools` 节点完成只读读取，再由 `approval` 节点单独拦截写操作，绝不泄露未批准写入。

## 3. 刷新恢复、废弃审批与幂等保护

- **页面刷新不丢卡**：重新打开会话时，前端经 `POST /tasks/confirmation` 从 `AsyncPostgresSaver` 恢复当前挂起的确认卡。
- **跳过卡片直接发新消息**：若用户未点击确认卡而是直接发起新对话，v2 会在新回合自动闭环上次悬空的 `tool_calls`（防上游 HTTP 400 死锁），并使旧卡片失效；重复点击已处理卡片也会被安全短路。
- **确定性 `Idempotency-Key`**：写工具基于 `(thread_id, checkpoint_id, step, action, canonical_payload)` 生成 SHA-256 幂等键，由主站 `api_idempotency_key` 表（7 天 TTL 自动清理）保证网络重试绝不重复创建公告、待办、草稿或目录。
- **取消边界**：取消只能阻止尚未派发的操作，不能撤销主站已经提交的事务；需要回退已提交状态时，请发起新的反向操作（如将已发布文章设私）。

详细安全契约见[身份与写入](https://github.com/BigLeopardCat/saudade-blog-agent/blob/main/docs/identity-and-permissions.md)与[排障指南](https://github.com/BigLeopardCat/saudade-blog-agent/blob/main/docs/troubleshooting.md)。
