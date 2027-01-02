# 管理员后台定时任务（DBOS v3.4）

后台定时任务作为可选扩展挂载在 `ExtensionRegistry`（`dbos_scheduler`），仅在 **`SCHEDULING_ENABLED=true` 且 PostgreSQL DBOS 连接就绪** 时向 `admin` / `superadmin` 暴露按风险拆分的三个工具：`manage_schedule`（Tier 1，常规查询/提醒与巡检新建/启停/试跑）、`schedule_action`（Tier 2 安全红线，强制 HITL 确认，用于创建定时执行写动作）与 `cancel_schedule`（Tier 2，永久取消）。未启用或连接不可用时自动隐藏，绝不暴露占位工具。

---

## 1. 架构与进程分离

采用 **Web 控制面 + 独立 DBOS Worker** 双进程架构，避免多进程重复启动调度器：

```mermaid
flowchart LR
    Admin["管理员对话 / 任务面板"] --> Web["saudade-agent (FastAPI + DBOSClient)"]
    Web -->|"读写 workflow_schedules"| DB[("saudade_checkpoint\nschema: saudade_automations")]
    Web -.->|"原子落盘 0600"| Tok["data/delegations/owner_<uid>.token"]
    Worker["saudade-scheduler.service\n(python -m agent.scheduling.worker)"] <-->|"DBOS.launch() 轮询与步骤恢复"| DB
    Worker -->|"读取 14 天 Scope::Background 令牌"| Tok
    Worker -->|"GET /api/v1/admin/{overview,diagnostics,todos}"| Blog["Saudade-Blog Rust BFF"]
    Worker -->|"POST /api/v1/admin/automation-results (run_id 幂等)"| Blog
```

- **Web 进程（`saudade-agent.service`）**：仅持轻量 `DBOSClient` 连接池（`pool_size=2`），负责 `manage_schedule` / `cancel_schedule` 工具与 `/automations`、`/automations/control` 内部控制面路由；每次管理员与 Agent 交互时，自动将 Rust 宿主签发的 14 天 `background_delegation` 原子写入 `0600` 文件（绝不存入 DBOS 数据库）。
- **Worker 进程（`saudade-scheduler.service` → `scripts/serve_scheduler.sh`）**：运行 `python -m agent.scheduling.worker`，通过 `DBOS.launch()` 轮询持久化调度表并执行 `@DBOS.workflow(name="saudade_scheduled_job")`，同时运行 ADR-0043 0-Token 确定性白名单预审与超时归档守护线程（默认 Fail-Closed）。

---

## 2. 支持的能力与安全护栏

### 支持的任务类型（`kind`）
- **提醒与只读巡检（`manage_schedule`，支持周期 `cron` 或一次性 `run_at`）**：
  1. `reminder`（定时提醒）：准点将已批准提醒正文投递为站内通知；
  2. `site_digest`（站点巡检简报）：汇总 `/api/v1/admin/{overview,diagnostics,todos}` 投递通知；
  3. `custom_brief`（定制巡检简报）：附带关注点说明的站点简报。
- **预批准结构化写动作（`schedule_action`，不可降级 HITL 确认红线，支持周期 `cron` 或一次性 `run_at`）**：
  4. `publish_announcement`：按 `runId` 幂等调用 `POST /api/protected/automation-announcements` 定时发布全站公告；
  5. `cleanup_notifications`：按 `Idempotency-Key` 调用 `POST /api/v1/admin/automation-actions` 清理已读非公告、非标星通知；
  6. `mark_notifications_read`：定时将非公告未读通知标为已读；
  7. `publish_talk`：定时发布说说；
  8. `publish_article`：定时公开指定草稿/私密文章并触发 RAG 增量同步。

### 硬性安全边界
- **严禁无人值守自由发挥**：后台 Worker 仅使用 `Scope::Background` 委托令牌，Rust 宿主在 `permissions.rs` 中间件层仅放行受控只读接口、幂等结果投递 `/api/v1/admin/automation-results` 与预批准结构化端点 `/api/protected/automation-announcements`、`/api/v1/admin/automation-actions`。
- **静态单轨与不可降级红线**：`schedule_action` 锁死在 `IMMUTABLE_CONFIRM_TOOLS`，且在 HITL `edit` 中锁定 `action_kind/cron/run_at/older_than_days/include_unread` 防止提权；一次性任务超过 24 小时宽限期自动跳过并清理，防止跨年误触；瞬时 5xx/网络故障抛出异常交由 DBOS 按幂等键安全重试。
- **防刷屏与多管理员隔离**：
  - 仅接受标准 5 段 Cron 表达式（时区固定 `Asia/Shanghai`），拒绝相邻间隔 `< 5 分钟` 的高频表达式（如 `* * * * *`）；
  - 禁用停机历史补跑（`automatic_backfill=False`），每名管理员最多维护 **20** 个任务；
  - 所有查询与变更强制校验 `context.owner_id == caller.uid`；
  - 每次执行使用确定性 `run_id = dbos_<sha256(workflow_id)[:32]>` 经 `/api/v1/admin/automation-results` 幂等去重，重试不会产生重复站内通知。

---

## 3. 配置与启用

在服务端运行环境文件（参考路径 `<runtime-env-file>`，如 `/etc/saudade/agent-runtime.env`，或本地 `.env`）配置：

```dotenv
SCHEDULING_ENABLED=true
# 留空时自动复用 CHECKPOINT_DSN（必须指向独立 Agent PostgreSQL 库，不能是博客业务库）
SCHEDULING_DSN=
# 管理员后台委托令牌私密存储目录（需仅对运行账号可读写）
DELEGATION_DIR=/var/lib/saudade-agent/data/delegations
```

启用并检查 systemd 服务：

```sh
sudo systemctl enable --now saudade-scheduler.service
sudo systemctl status saudade-agent.service saudade-scheduler.service
curl --noproxy '*' -sf http://127.0.0.1:8010/health
# 确认返回 dials.scheduler_active = true 且 extensions 包含 "dbos_scheduler"
```

---

## 4. 离线测试与验证

核心调度逻辑（DSN 归一化、Cron 防刷屏校验、`0600` 原子委托存储、多管理员隔离、Worker 采集与幂等投递、`/automations` 路由与版本冲突保护）均由离线单元测试覆盖：

```sh
uv run --frozen pytest -q tests/v2/test_scheduler.py tests/v2/test_extensions_and_mcp.py
```
