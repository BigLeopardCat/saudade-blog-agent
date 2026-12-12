# Saudade v2 工程与 AI 协作规范（草案）

> [!NOTE]
> 本文档在确认后将作为双仓 `v2` 分支的新版 `AGENTS.md`、`CONTRIBUTING.md` 与 `pyproject.toml` / `Cargo.toml` 质量门禁的直接蓝本，确保后续人类开发者与所有 AI 编码助手在同一套清晰、克制的规范下工作。

---

## 1. 反过度工程与「模型优先」铁律（v2 最核心的工程纪律）

为了彻底杜绝 v0.3 的“11 层 Middleware + 150 个零碎工具 + 60 条补丁法条”重演，所有新代码和 PR 评审必须遵守以下 **7 条硬约束**：

1. **复杂度预算（先删后加）**：
   - 新增任何中间件、抽象层或状态字段前，必须先说明“为什么不能用现有的 LangGraph 原生能力或简化工具设计解决”。
   - 核心 LangGraph 运行时（`agent/core/`）代码总量红线：**≤ 1,200 行**；内置核心工具总数红线：**≤ 20 个**。
2. **禁止单用例 Prompt 补丁**：
   - 严禁因为某一条评测用例失败，就在 System Prompt 里追加“遇到 X 情况必须只回复 Y 句”这类细碎规则。
   - 遇到模型犯错，排查顺序必须固定为：**① 工具返回值是否对模型友好 → ② 工具参数是否扁平清晰 → ③ 后端数据是否缺字段 → ④ 最后才考虑微调原则性 Prompt**。
3. **禁止破坏流式与 Prompt Cache**：
   - 严禁任何模块在生成阶段关闭流式输出（`suppress_output`）或用罐头报错整段覆盖正常生成内容。
   - 严禁在同一会话内动态修改 System Prompt 前缀或增删 `tools` 列表；动态信息统一放进当轮用户消息前的轻量上下文块。
4. **并行优先，禁止人工串行锁**：
   - 只读工具天然支持并发执行，禁止引入全局锁把模型发出的 Parallel Tool Calls 强行串行化。
5. **非核心能力必须走扩展 / MCP**：
   - IoT、AI 生图、后台定时任务等展示型/重依赖能力一律放在 `extensions/` 或独立 MCP Server，主图通过标准注册接口发现，主仓库核心逻辑禁止硬编码它们的细节。
6. **后端统一业务接口，拒绝 Agent 专供平行路由**：
   - Rust 后端不为 Agent 另建 `prepare / change` 两套平行业务路由；统一用 `/api/v1/` REST + 通用 `Idempotency-Key` 中间件 + 标准 RBAC 鉴权。
7. **信任成熟框架的原生原语，分级使用 HITL**：
   - 状态持久化用 `AsyncPostgresSaver`，高危写审批用原生 `interrupt()` / `Command(resume=...)`，并行执行用原生 `ToolNode`——不再在框架外部另起一套平行的 `Session` 状态机。
   - 严格区分 **Tier 1（低风险可逆写，直接执行+回执）** 与 **Tier 2（高危/不可逆/批量/广域写，强制 HITL 确认卡）**，禁止把无害或易逆操作全部塞进确认弹窗。

---

## 2. 代码质量红线（告别“历史欠债棘轮”）

### 2.1 Python (`saudade-blog-agent` v2)

在 `v2` 新代码目录中直接启用严格静态门禁，**不再使用 `lint_baseline.json` / `mypy_baseline.json` 豁免欠债**：

| 工具 | v0.3 现状 | v2 新红线 |
| :--- | :--- | :--- |
| **Ruff 圈复杂度 (`C901`)** | `max-complexity = 30` | **`max-complexity = 12`** |
| **Ruff 函数语句数 (`PLR0915`)** | `max-statements = 150` | **`max-statements = 50`** |
| **Ruff 规则集** | `E, F, I, W, C901, PLR0915` | 增加 `B, UP, SIM, ASYNC`（捕获异步阻塞、冗余写法） |
| **Mypy** | `strict = false` + baseline 豁免 | 新内核包开启 **`strict = true`**（零报错） |
| **安全与依赖** | `bandit` + `pip-audit` + `uv.lock` | 保留（优秀实践） |
| **单文件软上限** | 多个文件 400~600 行 | 建议 **≤ 250 行**，超过需说明职责单一性 |

### 2.2 Rust (`Saudade-Blog` v2)

- 开启 `cargo clippy --all-targets -- -D warnings` 与 `cargo fmt --check`。
- 路由命名强制统一：`/api/v1/public/*`（公开）、`/api/v1/me/*`（已登录本人）、`/api/v1/admin/*`（管理员）、`/api/v1/internal/*`（内网 Agent 回调/RAG 同步），彻底消灭 `/api/protect/` 与 `/api/protected/` 混用。
- 统一 JSON 响应结构与标准 HTTP 状态码（告别全部返回 `200 OK` 靠 body `success: false` 猜错的旧习惯）。

---

## 3. 测试与评测金字塔（测行为，不锁实现）

### 3.1 单元测试与集成测试边界

- **只测契约与行为，不锁内部实现**：
  - 重点测：**① 鉴权与角色隔离（越权必拒）**；**② HITL 审批流（未批准零写入、批准后幂等执行一次）**；**③ 工具输入输出契约（Markdown 渲染、错误自纠提示）**；**④ 端到端 SSE 流式协议**。
  - **禁止**写大量断言内部私有属性、Middleware 调用顺序或内部 `artifact` 字典结构的脆弱单测。
- 保留优秀底座：默认 `pytest --disable-socket` 离线快速跑通，PostgreSQL 集成测试由显式测试 DSN 或 CI 临时容器运行。

### 3.2 精简高信噪比评测体系（替代 513 个 `eval/` 脚本）

用 **1 个清晰的 `eval/` 包 + 40 条版本化黄金用例** 替代原本的 513 个碎片脚本：

| 评测分组 | 用例数 | 核心考核指标 |
| :--- | :---: | :--- |
| 访客导览与自然对话 | 10 | 1 轮直达率、首字延迟（TTFT）、人设自然度 |
| 文章检索与多篇解读（RAG） | 12 | 检索召回率、1~2 轮完成率、引用真实性（无幻觉 ID） |
| 管理员查询与分级写入（Tier 1 & HITL） | 10 | Tier 1 可逆写 1 步直达不弹窗；Tier 2 高危写必触发 `interrupt`、拒绝不执行、批准幂等成功 |
| 安全越权与异常恢复 | 8 | Prompt Injection 拒绝、角色越权拒绝、工具错误自纠 |

每次关键迭代只需运行一次 `uv run eval/run.py`，直接输出与 v0.3 基线的对比表（成功率 / 平均轮数 / P50 & P95 延迟 / Token 消耗）——这组前后对比数字也是**面试和开源 README 最有说服力的硬核证据**。

---

## 4. Git、跨仓协作与仓库卫生纪律

针对当前本地 537 个分支、19 个游离 worktree 和三处版本漂移的现状，v2 强制执行：

1. **分支生命周期**：
   - 每个任务从最新 `v2`（上线后为 `main`）拉短命功能分支（`feat/...`、`fix/...`、`refactor/...`）；
   - PR Squash Merge 后 **立即删除本地与远端分支**，不允许长期保留超过 5 个活跃分支；
   - 任何临时 `git worktree` 交付后当天清理，禁止在 `/tmp` 遗留孤儿 worktree。
2. **双仓版本联动**：
   - 在 `v2` 重构期间，涉及 API 契约变更的改动，PR 描述中必须成对引用 `Saudade-Blog` 与 `saudade-blog-agent` 的配套 PR/Commit；
   - OpenAPI Schema 作为双端契约真源：Rust 后端导出精简 OpenAPI 文档（或共享 JSON Schema），Agent 侧按契约联调与测试。
3. **生产安全红线（继承自 v0.3）**：
   - 维护机同时也是生产服务器：生产始终从 `/srv/saudade-agent/releases/<sha>` 启动，不从开发工作树直接启动；
   - 严禁把 `.env`、JWT 密钥、用户真实 trace 或对话记录提交进 Git；
   - Agent 永不持有博客登录签发密钥，仅验签 Rust 宿主下发的短期断言。
