# Runs API 与 SSE 流式协议（v2.2 现行规范）

> 当前生产与跨仓契约测试（`scripts/ci/chat_stack.py`）统一采用 **ADR-0041 Agent Protocol Runs API** 单轨网关；历史 v0.3 `/chat/stream/v2` 与 `/api/chat/discard` 协议已退役。

---

## 1. 端点映射（博客 BFF ↔ Agent 内网）

| 能力 | 浏览器调用（博客 BFF） | Agent 内网端点 |
| :--- | :--- | :--- |
| 创建并启动 Run | `POST /api/v1/chat/runs` | `POST /v1/threads/{thread_id}/runs` |
| 查询 Run 状态 | `GET /api/v1/chat/runs/{run_id}` | `GET /v1/runs/{run_id}` |
| 订阅 / 续传 SSE | `GET /api/v1/chat/runs/{run_id}/events` | `GET /v1/runs/{run_id}/events` |
| 提交 HITL 审批 | `POST /api/v1/chat/runs/{run_id}/resume` | `POST /v1/runs/{run_id}/resume` |
| 协作取消 Run | `POST /api/v1/chat/runs/{run_id}/cancel` | `POST /v1/runs/{run_id}/cancel` |
| 刷新恢复挂起卡 | `POST /api/chat/task/confirmation` | `POST /tasks/confirmation` |
| 读取 / 回退历史 | `GET /api/v1/chat/conversations/{id}/messages` · `POST .../rewind` | 由宿主与 Checkpoint 清理协同 |

- **幂等创建与单活跃锁**：`POST /runs` 经 `(thread_id, client_turn_id)` 部分唯一索引防重提交，同会话同时仅允许一个活跃 Run（冲突返回 `409`）。
- **终态结算**：Run 到达终态（`succeeded` / `interrupted` / `cancelled` / `failed`）后，Agent 使用独立密钥 `RUN_SETTLE_SECRET` 签名回调宿主 `POST /api/v1/internal/runs/{run_id}/settle` 幂等落库（提交或退回预扣额度）。

---

## 2. 标准 SSE 帧与事件类型

每帧严格按 `id:` → `event:` → `data:` + 空行输出，并持久化至 `agent_run_event` 表；断线重连携带 `Last-Event-ID` 即可按序补发遗漏帧，订阅退出前自动执行最终事件排空以防终态竞态丢失。

| `event` | 关键 `data` 字段 | 语义与前端行为 |
| :--- | :--- | :--- |
| `accepted` | `{run_id, thread_id, trace_id}` | Run 已受理并开始执行 |
| `token` | `{text}` | 流式正文增量（已通过 `CanaryStreamGuard` 出口防护） |
| `tool_start` | `{call_id, tool}` | 工具调用开始；前端按 `call_id` 精确匹配并发同名工具进度行 |
| `tool_end` | `{call_id, tool, status}` | 工具调用结束，原地收敛对应进度条目动画与状态 |
| `client_action` | `{action, target, ...}` | 受信任工具的结构化页面动作（跳转/切主题/微聚光灯/打开钓鱼）；正文文本绝不触发动作 |
| `approval_request` | `{proposal_id, title, items, ...}` | LangGraph `interrupt()` 挂起，渲染中文结构化确认卡并锚定于当前回复 |
| `done` | `{reply}` | 本轮正常完成（无挂起审批） |
| `cancelled` | `{run_id}` | 已协作取消 |
| `error` | `{code, message, trace_id}` | 终态异常；不将半成品保存为完整回答 |

---

## 3. 出口安全与多标签页协同

- **系统提示词金丝雀守卫（`agent/v2/canary.py`）**：`CanaryStreamGuard` 在流式出口零延迟放行正常文本，跨任意 chunk 边界拦截进程金丝雀泄露，截断后续输出并替换为安全拒绝文案，同时记录 `[v2.canary]` 告警与 `prompt_canary` 脱敏计数。
- **跨标签页状态同步（`BroadcastChannel`）**：审批卡的弹出、忙碌与结算（`proposal_resolved`）及用户偏好/会话临时放行（`prefs_sync`、`session_allow_sync`）在同源多标签页间实时同步，已结算卡片刷新或跨页切回均不会复活。
- **刷新恢复**：页面刷新或新开标签页时，挂起审批卡通过 `POST /tasks/confirmation` 从 `AsyncPostgresSaver` 投影恢复；已处理卡片被安全短路，不重复触发写入。
