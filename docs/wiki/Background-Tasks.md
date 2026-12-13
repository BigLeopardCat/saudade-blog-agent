# DBOS 后台定时提醒与站点只读巡检

后台定时任务由独立的 **DBOS v3.4 Worker（`saudade-scheduler.service`）** 持久化执行，仅在开启 `SCHEDULING_ENABLED=true` 且 Worker 就绪时向管理员开放 `manage_schedule` 工具。

## 1. 支持的三类任务

| 类型（`kind`） | 用途 | 执行方式 |
| --- | --- | --- |
| **`reminder`** | 准点站内提醒（如每周五写周记、月底备份提醒） | 到点直接投递已批准正文，零模型开销 |
| **`site_digest`** | 站点运营与健康巡检简报 | 到点以 `Scope::Background` 令牌拉取只读运营总览、主机 CPU/内存/服务状态与未完成待办，汇总推送站内通知 |
| **`custom_brief`** | 带自定义巡检关注点的站点简报 | 在 `site_digest` 基础上附带任务说明，推送结构化站内通知 |

> **安全红线**：无人值守后台任务**仅做只读采集与站内通知投递**，主站委托白名单强制禁止其调用任何文章、图库、公告或账号写接口，绝不绕过 HITL 自动改业务数据。

## 2. 创建、查看与立即试跑

在对话框直接向泠月喵提出需求：

> “帮我新建一个每天早上 9 点的站点巡检定时任务，关注待审核评论和磁盘空间。”

1. Agent 解析为 5 段 Cron（`0 9 * * *`，固定时区 `Asia/Shanghai`）并调用 `manage_schedule(action="create")`，**弹出 Tier 2 确认卡**。
2. 核对卡片中的任务名称、Cron 周期与执行内容后点击「确认执行」。
3. 随时可问“查看我当前的定时任务”（`action="list"`，Tier 0 只读直出），核对任务编号（`sc_...`）、状态与上次触发时间。
4. 想马上验证效果，可说“帮我立即试跑一下定时任务 `sc_...`”（`action="trigger"`，确认后 DBOS Worker 秒级执行并推送站内通知）。

## 3. 暂停、恢复、取消与任务面板

- 在聊天中随时可对自己的任务执行 `pause`（暂停）、`resume`（恢复）或 `cancel`（永久取消），均会弹出确认卡并严格校验归属权（多管理员隔离）。
- 主站聊天任务面板（`GET /api/chat/tasks`）实时展示当前管理员的 DBOS 定时任务，并支持经 `/api/chat/schedules/cancel` 直接取消。

## 4. 运行限制与凭据保活

- **防刷屏约束**：仅支持标准 5 段 Cron，相邻两次触发间隔不得短于 **5 分钟**；单管理员上限 **20** 个任务；停机期间不自动补跑历史任务。
- **幂等防重**：每次执行生成确定性 `run_id` 经 `/api/protected/automation-results` 投递，网络重试不会产生重复通知。
- **30 天后台委托自动续期**：管理员每次与 Agent 交互时，主站自动签发 30 天有效期的 `Scope::Background` 委托令牌并由 Agent 以 `0600` 权限落盘刷新；若超过 30 天未登录对话，只需打开站点和泠月喵聊一句即可自动恢复。

部署与排障细则见[DBOS 后台计划规范](https://github.com/BigLeopardCat/saudade-blog-agent/blob/main/docs/scheduling.md)与[排障指南](https://github.com/BigLeopardCat/saudade-blog-agent/blob/main/docs/troubleshooting.md)。
