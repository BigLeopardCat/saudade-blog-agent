# DBOS 后台定时任务与 0-Token 预审守护

后台调度与无人值守守护由独立的 **DBOS v3.4 Worker（`saudade-scheduler.service`）** 运行。仅在开启 `SCHEDULING_ENABLED=true` 且 PostgreSQL DBOS 连接就绪时，向管理员开放按风险拆分的三个工具：`manage_schedule`（Tier 1）、`schedule_action`（Tier 2 安全底线）与 `cancel_schedule`（Tier 2）。

## 1. 支持的任务类型（周期 Cron 与一次性 `run_at`）

### 只读采集与提醒（`manage_schedule`，Tier 1）

| 类型（`kind`） | 用途 | 执行方式 |
| --- | --- | --- |
| **`reminder`** | 准点站内提醒（支持周期 Cron 或一次性 `run_at`） | 到点直接投递提醒正文，零模型开销 |
| **`site_digest`** | 站点运营与健康巡检简报 | 到点以 `Scope::Background` 拉取只读运营总览、主机诊断与待办，推送站内通知 |
| **`custom_brief`** | 带自定义巡检关注点的站点简报 | 在 `site_digest` 基础上附带关注说明，推送结构化站内通知 |

### 预批准结构化写动作（`schedule_action`，Tier 2 强制确认）

支持周期 Cron 或指定 `run_at`（`YYYY-MM-DD HH:MM`，`Asia/Shanghai`）的一次性定时执行，创建时**强制弹出确认卡**（位于不可降级 `safety_floor`）：

1. **`publish_announcement`**：到点按 `runId` 幂等发布全站公告；
2. **`publish_talk`**：到点发布说说动态；
3. **`publish_article`**：到点将指定草稿/私密文章公开发布并在事务提交后触发 RAG 同步；
4. **`cleanup_notifications`**：按天数与已读条件清理旧通知；
5. **`expire_escalations`**：归档超时未处理的异步升级工单。

> **安全边界**：后台 Worker 仅使用 `Scope::Background` 委托令牌，Rust 中间件层只放行显式只读白名单及上述预批准结构化端点（`/api/v1/admin/automation-results`、`/api/v1/admin/automation-actions`、`/api/protected/automation-announcements`），严禁模型在无人值守阶段自由拼装任意写请求。

## 2. 管理、面板控制与故障重试

- **常规管理（`manage_schedule`，Tier 1）**：支持查询、创建提醒/简报、暂停、恢复（过期一次性任务拒绝恢复）与立即试跑。
- **永久取消（`cancel_schedule`，Tier 2）**：不可逆移除定时任务，强制弹出中文确认卡并校验创建者归属权。
- **任务面板**：主站聊天任务面板（`GET /api/chat/tasks`）实时展示当前管理员的定时任务与倒计时，支持直接**暂停、恢复、立即试跑或取消**（并发操作加锁防重）。
- **容错与一次性清理**：遇到临时 HTTP 5xx 或网络异常时抛出给 DBOS 自动重试；一次性任务仅在到点实际执行成功后才自动移除（手动提前试跑或执行失败均保留原计划）。

## 3. ADR-0043 0-Token 确定性预审守护线程

`saudade-scheduler.service` 同时托管 ADR-0043 的后台守护线程，定期通过带时间戳防重放 HMAC-SHA256 签名的 `/api/v1/internal/escalations/*` 执行两项 0-Token 任务：

1. **超时归档**：对长期未处理的异步运营协作单按策略归档并通知用户。
2. **白名单自动预审（默认 Fail-Closed）**：仅当管理员通过 `ops_memory(action='set', kind='rule', key='pretriage.quota_adjust', ...)` 显式启用规则，且申请同时满足额度已用门槛、30 天自动次数上限与账号风控校验时，才调用宿主内部预审端点自动重置额度并写入完整审计日志。

## 4. 运行限制与凭据保活

- **防刷屏约束**：全 24 小时窗口内任意相邻两次触发间隔不得短于 **5 分钟**；单管理员上限 **20** 个任务；停机超过 24 小时的过期一次性任务不补跑。
- **幂等防重**：每次执行生成确定性 `run_id` 经宿主接口投递，网络重试不会产生重复通知或重复发布。
- **14 天后台委托自动续期**：管理员每次与 Agent 交互时，主站自动签发 **14 天** 有效期的 `Scope::Background` 委托令牌并由 Agent 以 `0600` 权限原子落盘刷新；过期只需打开站点和泠月喵聊一句即可自动续期。

部署与排障细则见 [DBOS 后台计划规范](../scheduling.md) 与 [排障指南](../troubleshooting.md)。
