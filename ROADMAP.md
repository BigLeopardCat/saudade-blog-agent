# Saudade v2 双仓联动重构路线图（Roadmap）

- **总策略**：**冻结线上 v0.3（仅修致命故障）**，在 `Saudade-Blog` 与 `saudade-blog-agent` 双仓新建干净的 `v2` 主线分支并行推进，通过完整验收后一次性灰度切换上线，并保留一键回滚 v0.3 release 的安全网。
- **验收主线**：每个里程碑都有明确的 **Exit Criteria（退出判据）**，未达标不进入下一阶段。

```mermaid
flowchart LR
    M0["M0 基线止血与立项\n清理分支 + 冻结v0.3 + 新规范"] --> M1["M1 Rust 后端瘦身与数据层\n统一 /api/v1 + 幂等键 + RAG事件"]
    M1 --> M2["M2 极简 LangGraph 内核\n原生图 + 流式 + 并行只读 + RAG"]
    M2 --> M3["M3 HITL 审批与 MCP 生态\n原生interrupt + 管理员工具 + IoT MCP"]
    M3 --> M4["M4 量化对比评测与切换上线\n40用例对标v0.3 + 灰度切流 + 开源打磨"]
```

---

## M0：基线止血、仓库清理与规范落地

**目标**：消除当前多版本漂移与仓库垃圾，把新规范与架构蓝图正式落盘，打造干净的 `v2` 起跑线。

- **双仓工作项**：
  1. **对齐基线并打冻结标签**：核对线上运行版本（`cedfd2ca`）与两仓 `origin/main` / `cn_sora_blog` 差异，打上 `v0.3-frozen` 归档标签。
  2. **彻底清理 Git 卫生**：归档必要历史引用后，清理 19 个残留 `git worktree` 和 500+ 已合并/废弃分支，将活跃分支压回个位数。
  3. **创建 `v2` 开发主线**：在 `Saudade-Blog` 和 `saudade-blog-agent` 分别切出干净的 `v2` 分支。
  4. **落盘立项文档与新门禁**：提交确认后的 PRD、ADR-0040、新版 `AGENTS.md` / `CONTRIBUTING.md`、Roadmap，并为 `v2` 新代码开启严格 Ruff / Mypy / Clippy 门禁。
  5. **采集 v0.3 基准数据**：从线上真实 trace 和 20 条典型场景跑一次 v0.3 基线快照（平均轮数、P50/P95 延迟、成功率、Token 消耗），作为后续对比证据。

- **退出判据（Exit Criteria）**：
  - 两仓分支与 worktree 清爽归零；
  - `v0.3-frozen` 可随时独立部署回滚；
  - 新规范文档与 CI 门禁在 `v2` 分支生效。

---

## M1：Rust 后端（`Saudade-Blog`）接口统一与数据加载重构

**目标**：先修好地基——让后端为前端和 Agent 提供**同一套干净、聚合、标准幂等**的资源 API，从根源消除多步查询与状态双写。

- **核心工作项**：
  1. **建立统一 `/api/v1/` 路由层**：
     - 公开聚合读：`GET /api/v1/public/articles`（支持关键词、分类、标签、排序、分页，单次返回标题+摘要+分类标签+阅读/点赞/收藏统计）、`GET /api/v1/public/articles/{id}`（干净正文与元信息）、`GET /api/v1/public/site-overview`（公告/说说/留言/分类标签/关于）；
     - 本人域：`/api/v1/me/*`（收藏、通知、站内信、个人留言）；
     - 管理员域：`/api/v1/admin/*`（文章管理、评论/留言审核、分类标签、公告、待办、账号管理、统计概览）。
  2. **统一 `Idempotency-Key` 幂等中间件 + 乐观锁**：
     - 用标准 HTTP `Idempotency-Key`（存入 PostgreSQL 幂等表）+ 业务 RBAC 校验替代 10 组 `*-actions/prepare` 专供路由；
     - 在 `v2` 分支中逐步删除平行读接口和 `*-actions` 冗余模块。
  3. **事件驱动的轻量 RAG 同步**：
     - 文章发布、更新、可见性变更、删除时异步推送轻量 Webhook（`{event, article_id, updated_at}`）给 Agent；
     - 用轻量 `updated_at` 游标接口替代全表跑 `sha256` 的 `/api/public/rag/corpus`。
  4. **简化 Rust 侧聊天网关与数据表**：
     - Rust 仅负责：JWT 鉴权与短期身份断言签发、配额限流、SSE 透明转发、保存简洁的对话展示记录（`conversation` + `chat_message`）；
     - 剥离执行态胶水表（`pending_action` / `agent_task` / `chat_summary` 交由 Agent LangGraph `PostgresSaver` 单一管理）。

- **退出判据（Exit Criteria）**：
  - Rust `/api/v1/` 核心读/写接口完整通过集成测试与 `cargo clippy -D warnings`；
  - 导出一份干净的 API 契约文档供 Agent 侧联调；
  - 单次文章查询即可拿到完整元数据与统计，不再需要二次查 stats。

---

## M2：教科书级 LangGraph 核心运行时 + 访客导览与文章解读

**目标**：用 **≤ 1,200 行清晰代码** 跑通访客侧全链路，让 `deepseek-v4.1-flash` 展现真正实力——快、准、全程流式、自然好聊。

- **核心工作项**：
  1. **新建极简 LangGraph 核心（`agent/core/`）**：
     - 单一强类型 `AgentState` + 原生 3 节点 `StateGraph`（`agent` ↔ `tools` / `approval`）+ `AsyncPostgresSaver`；
     - 全程 `astream(..., stream_mode=["messages", "updates"])` 真流式输出，支持原生并行工具调用；
     - 极简滑动窗口 + 阈值摘要记忆管理。
  2. **重构 RAG 与文章阅读工具（面向 LLM 友好）**：
     - 实现 `search_articles`、`read_article`（短文直接完整 Markdown，长文给目录+按标题读章节，彻底废除 64 位 `revision` 协议帧）、`browse_site`、`page_action`；
     - 接入 Rust 推送的文章变更 Webhook，实现秒级增量更新 BM25 + pgvector。
  3. **重写简洁原则型 System Prompt**：
     - 控制在 500~800 字内，保持角色前缀与工具列表 100% 静态以吃满 `deepseek-v4.1-flash` Prompt Cache；
     - 恢复自然猫娘/角色语气与清晰行动原则。
  4. **对齐前端 Live2D 看板娘 SSE 协议**：
     - 精简 SSE 事件类型（`token`、`tool_start`、`tool_end`、`client_action`、`approval_request`、`done`、`error`），前端直接流畅渲染流式正文与文章卡片。

- **退出判据（Exit Criteria）**：
  - 访客核心场景（导览/特效/文章搜索/长文解读/多轮闲聊）端到端跑通；
  - `deepseek-v4.1-flash` 实测：**简单查询 1~2 轮完成、全程流式无卡顿、无罐头报错替换**；
  - 核心运行时代码通过 `ruff (C901<=12)` 与 `mypy --strict`。

---

## M3：原生 HITL 审批 + 管理员高频工具 + MCP / 插件生态

**目标**：补齐已登录个人域与管理员高频事务，并以**标准 MCP Server 与清晰插件边界**落地 IoT、AI 生图与 DBOS 定时委托，形成面试与开源的核心亮点。

- **核心工作项**：
  1. **三层风险分级路由与 LangGraph 原生 HITL 确认流**：
     - 实现统一的 `classify_risk(tool, args)` 路由：Tier 1（收藏、标已读、待办增改、单篇标签/置顶等可逆写）携带 `Idempotency-Key` 直接执行并回报清晰回执；
     - Tier 2（删除、批量变更、公开发布/广播、账号风控改角色、定时任务/生图）路由至 `approval` 节点，调用 `interrupt(proposal)` 暂停并下发结构化确认卡，用户确认/修改后经 `Command(resume=...)` 恢复并幂等执行。
  2. **上线精简个人域与管理员域工具（合计 ≤ 12 个粗粒度工具）**：
     - 个人域：`my_inbox`、`my_activity`、`my_action`；
     - 管理员域：`admin_overview`、`admin_list`、`admin_manage_article`、`admin_moderate`、`admin_manage_taxonomy`、`admin_manage_announcement`、`admin_manage_todo`、`admin_manage_account`；
     - 编辑器协作：保留简洁的当前草稿阅读与润色/摘要建议工具。
  3. **落地可插拔扩展 / MCP 生态**：
     - **IoT / ESP32**：拆分为独立 **MCP Server（`mcp_servers/iot/`）**，通过标准 MCP 协议挂载，写明独立 README 与开关配置；
     - **DBOS 后台定时委托**：收口为 `extensions/scheduler/` 插件（仅向主图暴露 1 个 `manage_schedule` 工具）；
     - **AI 生图与图库**：收口为 `extensions/gallery/` 可选子图插件，默认可按配置开关。

- **退出判据（Exit Criteria）**：
  - 管理员全套高频读写与 HITL 审批（确认、取消、拒绝修改、断线重连恢复、幂等防重）全部通过端到端集成测试；
  - 禁用全部扩展时，核心博客 Agent 零报错独立启动；启用 IoT MCP Server 后可无缝发现并调用设备工具。

---

## M4：40 用例量化对比验收、灰度上线与开源打磨

**目标**：拿出硬核的 **v0.3 vs v2 量化对比报告**，安全切换线上服务，并将仓库打磨成拿得出手的开源与面试代表作。

- **核心工作项**：
  1. **建设精简 40 用例黄金评测集（替代旧 513 个脚本）**：
     - 覆盖访客导览、RAG 检索解读、管理员 HITL、安全越权四大组；
     - 使用同一个 `deepseek-v4.1-flash` 跑出 **v0.3 vs v2 同题对照报告**（任务成功率、平均工具轮数、TTFT / 端到端耗时、Token 消耗与 Cache 命中率、代码行数对比）。
  2. **清理旧代码并合并主线**：
     - 在 `v2` 分支彻底删除废弃的旧 `agent/runtime`（11 层 middleware）、旧 150 工具/30 domain loaders、旧 500+ 碎片 eval 脚本以及 Rust 侧已废弃的平行路由；
     - 备份生产数据库与配置，执行完整发布演练与回滚演练。
  3. **灰度切换上线 `saudade.site`**：
     - 发布固定 release，先用管理员账号灰度验证 24~48 小时，确认日志/延迟/审批/RAG 同步无异常后全面切换。
  4. **开源与面试展示包装**：
     - 重写两仓首页 `README.md`（清晰架构图、核心亮点、v0.3→v2 演进复盘与实测对比数据、5 分钟 Docker/本地启动指南、MCP 扩展开发指南）；
     - 整理简明文档导航（删掉历史流水账），录制 2~3 个流畅交互演示 GIF（流式 RAG 解读、HITL 确认卡、IoT MCP 联动）。

- **退出判据（Exit Criteria）**：
  - 40 用例核心评测通过率 **≥ 90%**，平均轮数与延迟显著优于 v0.3；
  - 安全越权与未确认写入 **零漏过**；
  - `saudade.site` 稳定运行 v2，v0.3 release 保留冷备回滚入口；
  - 仓库结构清晰整洁，陌生开发者可按 README 10 分钟内读懂核心架构并跑起项目。
