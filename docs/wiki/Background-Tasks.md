# DBOS 后台定时任务与 0-Token 预审守护

后台调度与无人值守守护由独立的 **DBOS v3.4 Worker（`saudade-scheduler.service`）** 运行。仅在开启 `SCHEDULING_ENABLED=true` 且 PostgreSQL DBOS 连接就绪时，向管理员开放 `manage_schedule`（Tier 1）与 `cancel_schedule`（Tier 2）两个工具。

## 1. 支持的三类定时任务

| 类型（`kind`） | 用途 | 执行方式 |
| --- | --- | --- |
| **`reminder`** | 准点站内提醒（如每周五写周记、月底备份提醒） | 到点直接投递提醒正文，零模型开销 |
| **`site_digest`** | 站点运营与健康巡检简报 | 到点以 `Scope::Background` 令牌拉取只读运营总览、主机诊断与待办，汇总推送站内通知 |
| **`custom_brief`** | 带自定义巡检关注点的站点简报 | 在 `site_digest` 基础上附带关注说明，推送结构化站内通知 |

> **安全红线**：无人值守定时任务**仅做只读采集与站内通知投递**，宿主 `Scope::Background` 委托白名单在中间件层强制禁止调用任何业务写接口。

## 2. 创建、管理与永久取消

- **创建 / 查询 / 启停 / 试跑（`manage_schedule`，Tier 1）**：在对话中说明周期与内容（标准 5 段 Cron，时区固定 `Asia/Shanghai`），参数明确时直接执行并返回任务编号（`sc_...`）与回执。
- **永久取消（`cancel_schedule`，Tier 2）**：不可逆移除定时任务，强制弹出中文确认卡并校验创建者归属权（多管理员隔离）。
- **任务面板**：主站聊天任务面板（`GET /api/chat/tasks`）实时展示当前管理员的定时任务并支持直接取消。

## 3. ADR-0043 0-Token 确定性预审守护线程

`saudade-scheduler.service` 同时托管 ADR-0043 的后台守护线程，定期通过带时间戳防重放 HMAC-SHA256 签名的 `/api/v1/internal/escalations/*` 执行两项 0-Token 任务：

1. **超时归档**：对长期未处理的异步运营协作单按策略归档并通知用户。
2. **白名单自动预审（默认 Fail-Closed）**：仅当管理员通过 `ops_memory(action='set', kind='rule', key='pretriage.quota_adjust', ...)` 显式启用规则，且申请同时满足额度已用门槛、30 天自动次数上限与账号风控校验时，才调用宿主内部预审端点自动重置额度并写入完整审计日志。

## 4. 运行限制与凭据保活

- **防刷屏约束**：相邻两次触发间隔不得短于 **5 分钟**；单管理员上限 **20** 个任务；停机期间不自动补跑历史任务。
- **幂等防重**：每次执行生成确定性 `run_id` 经 `/api/v1/admin/automation-results` 投递，网络重试不会产生重复通知。
- **14 天后台委托自动续期**：管理员每次与 Agent 交互时，主站自动签发 **14 天** 有效期的 `Scope::Background` 委托令牌并由 Agent 以 `0600` 权限落盘刷新；若超过 14 天未登录对话，只需打开站点和泠月喵聊一句即可自动续期。

部署与排障细则见 [DBOS 后台计划规范](../scheduling.md) 与 [排障指南](../troubleshooting.md)。
