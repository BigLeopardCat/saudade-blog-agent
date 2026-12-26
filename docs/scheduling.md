# 管理员后台定时任务（DBOS v3.4）

后台定时任务作为可选扩展挂载在 `ExtensionRegistry`（`dbos_scheduler`），仅在 **`SCHEDULING_ENABLED=true` 且 PostgreSQL DBOS 连接就绪** 时向 `admin` / `superadmin` 暴露按风险拆分的两个工具：`manage_schedule`（Tier 1，常规查询/新建/启停/试跑）与 `cancel_schedule`（Tier 2，永久取消，强制 HITL 确认）。未启用或连接不可用时自动隐藏，绝不暴露占位工具。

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
1. **`reminder`（定时提醒）**：按 Cron 准点将已批准提醒正文投递为博主站内通知，零模型消耗、完全确定性。
2. **`site_digest`（站点运营与健康巡检简报）**：按 Cron 拉取主站只读 `/api/v1/admin/overview`、`/api/v1/admin/diagnostics` 与 `/api/v1/admin/todos`，汇总文章数、近期阅读、待审评论/留言、CPU/内存/核心服务状态与近期待办，投递站内通知。
3. **`custom_brief`（带巡检说明的站点简报）**：在 `site_digest` 基础上附带任务巡检关注点说明，结果以结构化简报投递站内通知。

### 硬性安全边界
- **严禁无人值守破坏性写入**：后台 Worker 仅使用 `Scope::Background` 委托令牌，Rust 宿主在中间件层强制禁止其调用任何文章/图库/账号/公告写接口，仅允许只读 `GET` 与幂等结果投递 `POST /api/v1/admin/automation-results`。
- **静态单轨风险边界**：`manage_schedule(action="list")` 为只读（支持去重），`create` / `pause` / `resume` / `trigger` 归属 Tier 1 直接执行并返回回执；永久取消任务独立拆分为 Tier 2 工具 `cancel_schedule`，强制进入 `HumanInTheLoopMiddleware` 确认卡。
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
