# ADR-0040：Saudade v2 双端联动极简架构决策

- **状态**：已落地主线（`v1.0.0`）；部分运行契约与单轨收敛由 [ADR-0041](adr-0041-v2.1-runtime-convergence.md) 细化
- **日期**：2026-12-12
- **取代**：v0.3 的 11 层 `AgentMiddleware` 叠层运行时、30 领域 `load_*` 动态工具加载器、Rust 侧平行 `*-actions/prepare` 专供接口

---

## 1. 背景与核心问题

v0.3 在安全边界和工程可观测性上积累了扎实基础，但在实际使用与开源展示层面暴露出 5 个结构性矛盾：

1. **框架被架空**：`create_agent(..., tools=[])` 外叠了 11 层自定义 Middleware + 父子双图，`SessionMiddleware` 维护了一套平行状态，且 `OrderedToolsMiddleware` 强行串行化所有工具调用。
2. **工具粒度爆炸**：150 个 1:1 REST 工具被迫套上 30 个 `load_*_info_tools` 假加载器与动态淘汰机制，既多消耗 1~2 轮 LLM 调用，又打穿 KV Prompt Cache。
3. **数据加载反大模型**：6 态 `ReadSelection` 嵌套 Union 参数要求模型原样抄写 64 位 SHA256 哈希；检索结果返回密集协议帧 JSON；`ArticleMiddleware` 查完文章就关闭流式输出，甚至整段替换模型回答。
4. **Rust 后端被双份污染**：同一资源存在“网页 REST”与“Agent 专供读/`prepare` 写”两套平行路由，且全库 RAG 同步每次分页都对全表跑 `sha256`。
5. **会话状态双写分裂**：Rust 的 7 张聊天表与 Agent 的 LangGraph Checkpoint 各自保存执行态和待确认态，胶水同步代码繁重。

---

## 2. 目标架构总览

v2 采用 **「Rust 统一业务底座 + 教科书级 LangGraph 内核 + MCP/插件化扩展」** 三层清晰结构：

```mermaid
flowchart LR
    UI["Live2D 看板娘 / 聊天面板"] <-->|"HTTPS / SSE"| Rust["Rust 博客宿主 (Saudade-Blog)"]
    Rust -->|"统一业务 REST + Idempotency-Key"| PG_Blog[("PostgreSQL 业务库")]
    Rust -->|"JWT 短期断言 + SSE 转发"| API["FastAPI 网关 (saudade-blog-agent)"]
    Rust -.->|"文章变更 Webhook"| RAG["Hybrid RAG 索引服务 (BM25 + pgvector)"]

    subgraph AgentCore["教科书级 LangGraph 核心运行时"]
        API --> Graph["StateGraph: agent / tools / approval"]
        Graph <--> Ckpt[("PostgreSQL LangGraphSaver")]
    end

    Graph --> CoreTools["内置核心工具 (<= 20 个粗粒度工具)"]
    CoreTools --> Rust
    CoreTools --> RAG

    subgraph Extensions["可插拔扩展 / MCP 生态"]
        MCP_IoT["MCP Server: IoT / ESP32"]
        Ext_Img["Plugin: AI 生图与图库"]
        Ext_Job["Plugin: DBOS 后台定时委托"]
    end

    Graph -.->|"标准 MCP / Tool Registry"| Extensions
```

---

## 3. 核心架构决策（6 项）

### 决策 1：回归教科书级原生 LangGraph（彻底移除 11 层 Middleware 魔改）

核心执行图只保留 **3 个清晰节点**，全部状态归入单一强类型 `AgentState`（`TypedDict`），由原生 `AsyncPostgresSaver` 持久化：

```mermaid
stateDiagram-v2
    [*] --> agent
    agent --> tools: Tier 0 只读 / Tier 1 低风险可逆写 (直接执行，只读并发)
    agent --> approval: Tier 2 高危 / 不可逆 / 批量 / 广域写操作
    agent --> [*]: 纯文本回复 (全程流式输出)
    tools --> agent: 返回 LLM 友好的 Markdown 结果与清晰回执
    approval --> tools: interrupt() 恢复且用户批准
    approval --> agent: interrupt() 恢复且用户拒绝/补充修改
```

- **原生并行工具调用**：使用 LangGraph 原生异步 `ToolNode`（或极简并发分发器），同一轮中的多个只读查询并发执行；彻底删除 `OrderedToolsMiddleware` 的 `threading.Condition` 串行锁。
- **三层风险分级与原生 HITL 审批**：由统一风险评估函数 `classify_risk(tool, args)` 在路由边动态判定，不再“一刀切全弹窗”：

| 风险层级 | 判定标准 | 典型操作 | 执行方式 |
| :--- | :--- | :--- | :--- |
| **Tier 0：只读 & 瞬态 UI** | 无持久化变更 | 检索/读文章、看统计、页面跳转/主题/特效、查收件箱 | **直接并发执行** |
| **Tier 1：低风险可逆写** | 影响局限于个人或单条易逆整理，无删除、无公开广播、无权限变更 | 收藏/取消收藏、标通知/私信已读、新建/完成/改期待办、单篇文章增删标签或改置顶、创建标签/分类 | **直接执行 + 携带 `Idempotency-Key` 幂等落库 + 返回清晰变更回执**（不打断对话） |
| **Tier 2：高危 / 不可逆 / 广域影响** | 任何**删除**、**批量变更**（`len(ids) > 1`）、**公开发布/广播**、**账号风控/角色变更**、**外部配额消耗/定时任务** | 删文章/删评论留言/删公告/删通知/删分类标签/删待办；发布/修改全站公告、公开文章发布、给他人发通知；封禁/禁言/改用户角色；创建定时任务、发起 AI 生图 | 路由至 `approval` 节点，调用 LangGraph 原生 `interrupt(proposal)` 下发确认卡，批准后经 `Command(resume=...)` 执行 |

> [!TIP]
> 路由判定同时看**工具静态元数据**和**运行时参数**（例如同一个 `admin_manage_article` 工具，给单篇加标签属于 Tier 1 直接执行，而 `action="delete"`、`action="publish"` 或 `len(article_ids) > 1` 自动升级为 Tier 2 触发确认卡），并支持通过配置开关在“标准模式 / 严格模式”间切换。
- **全程真流式**：通过 `graph.astream(..., stream_mode=["messages", "updates"])` 直接向 SSE 转发 token 和工具进度，**永久禁止 `suppress_output` 憋字和整段替换回答**。
- **原生上下文管理**：使用简洁的消息滑动窗口 + 阈值异步摘要（仅在超过上下文 75% 时触发），删除自定义的多层预算仲裁器与 `operation_input` 锁菜单。

---

### 决策 2：面向 `deepseek-v4.1-flash` 的工具与数据加载设计

`deepseek-v4.1-flash` 能力充足，关键在于**给它人话、扁平参数和稳定的前缀**：

1. **静态前缀吃满 Prompt Cache**：
   - 按调用者角色（`visitor` / `user` / `admin`）绑定**固定不变的 System Prompt + 固定顺序的 Tools 列表**；
   - 彻底删除 30 个 `load_*_info_tools` 假加载器与动态菜单淘汰；
   - 动态上下文（当前时间、当前浏览页面 URL/标题、登录用户角色）仅以**单条精简的上下文块**附在当前轮用户输入前，不改动历史消息和系统前缀。
2. **工具收敛到 ≤ 20 个高内聚粗粒度工具**（扁平参数，杜绝嵌套 discriminated union）：
   - **访客/公开域（约 6 个）**：
     - `search_articles(query, category?, tag?, sort_by="relevance"|"views"|"latest", limit=5)`：一步融合关键词 + 语义检索 + 元数据/统计/摘要返回。
     - `read_article(article_id, mode="auto"|"outline"|"section", section_title?)`：短文（≤ 6000 字）默认直接给完整干净 Markdown；长文自动返回目录大纲 + 首段，按标题读章节——**彻底废除 64 位 SHA256 `revision` 与 `offset` 协议**。
     - `browse_site(resource="announcements"|"guestbook"|"talks"|"taxonomy"|"about", limit=10)`：统一查看站点动态、分类标签与关于信息。
     - `page_action(action="navigate"|"theme"|"effect", target)`：统一页面跳转、暗黑模式与特效切换（直接执行，无需确认）。
   - **已登录个人域（约 3 个）**：
     - `my_inbox(kind="overview"|"notifications"|"messages", unread_only=true)`
     - `my_activity(kind="favorites"|"guestbook")`
     - `my_action(action="favorite"|"unfavorite"|"mark_read"|"delete_notification", ids)`（收藏/标已读为 Tier 1 直接执行，删通知为 Tier 2 走确认卡）
   - **管理员高频域（约 8 个，按 Tier 1 / Tier 2 自动分级执行或审批）**：
     - `admin_overview(scope="stats"|"moderation"|"health"|"todos", days=7)`
     - `admin_list(resource="articles"|"comments"|"guestbook"|"accounts"|"todos"|"announcements", filter?, limit=20)`
     - `admin_manage_article(action="publish"|"unpublish"|"pin"|"unpin"|"set_tags"|"delete", article_ids, ...)`
     - `admin_moderate(resource="comment"|"guestbook", action="approve"|"reject"|"delete", ids)`
     - `admin_manage_taxonomy(resource="category"|"tag", action="create"|"update"|"delete", ...)`
     - `admin_manage_announcement(action="create"|"update"|"delete", ...)`
     - `admin_manage_todo(action="create"|"complete"|"reschedule"|"delete", ...)`
     - `admin_manage_account(action="freeze"|"unfreeze"|"mute"|"unmute"|"set_role"|"notify", user_id, ...)`
3. **LLM 友好的工具返回值格式**：
   - 工具默认返回**精简 Markdown + 关键 ID/链接**（例如 `- [#42 深入理解 Rust 异步](/article/42) | 浏览 1280 | 标签: Rust`），只保留模型回答真正需要的字段，删除 `document_revision`、`section_schema`、`body_evidence`、`read_requests` 等协议噪音。
   - **单条工具输出软上限（如 ~4000 tokens）**：超过时做干净截断并提示可按章节阅读，不抛出阻断性异常。

---

### 决策 3：插件化与 MCP 扩展架构（面试与开源核心亮点）

将非核心、重依赖或展示型能力从主运行时彻底解耦：

| 扩展能力 | 接入形态 | 独立价值与解耦效果 |
| :--- | :--- | :--- |
| **IoT / ESP32 OLED** | **标准 MCP Server**（`saudade-mcp-iot`，通过 `langchain-mcp-adapters` 接入） | 真正落地 Model Context Protocol；不启用时不占任何代码路径与上下文。 |
| **AI 生图与图库管理** | **独立扩展插件**（`extensions/gallery/`） | 可配置开关；复杂多步生图封装为独立 LangGraph 子图。 |
| **DBOS 后台定时委托** | **独立扩展插件**（`extensions/scheduler/`） | 暴露 `manage_schedule(action="list"|"create"|"pause"|"cancel", ...)` 1 个工具给主图；DBOS Worker 独立进程运行，通过宿主通知接口交付结果。 |

---

### 决策 4：Rust 后端（`Saudade-Blog`）联动清理与接口统一

1. **统一 `/api/v1/` 资源接口，消除“两套平行 API”**：
   - 网页前端和 Agent 共用同一套清晰 REST 资源端点（逐步下线 `/api/public/articles` vs `/api/public/notes`、`/api/protect/*` vs `/api/protected/*` 的历史分裂）。
   - 文章列表/搜索接口默认聚合返回 `category`、`tags`、`views/likes/favorites`、简短摘要，彻底消灭 Agent 的 N+1 查询。
2. **用标准 `Idempotency-Key` + 乐观锁取代 10 组 `*-actions/prepare` 专供路由**：
   - Rust 后端不再维护 10 套 `prepare / change / targets` 两阶段代码；
   - 写操作安全由三道标准机制保证：
     1. Agent 侧 **LangGraph HITL `interrupt()`** 展示清晰变更摘要给用户确认；
     2. 确认通过后，Agent 携带服务端签发的一次性 **`Idempotency-Key`** + 当前登录者的短期 **JWT 断言**调用标准 Rust 写接口；
     3. Rust 侧通用中间件校验 `Idempotency-Key`（防重复执行）+ 业务 RBAC 权限 + 目标存在性/版本校验。
3. **事件驱动的轻量 RAG 同步**：
   - 废除每次分页全表 `sha256` 的 `/api/public/rag/corpus` 重逻辑；
   - Rust 在文章创建/更新/发布状态变更/删除时，异步 POST 一个轻量内部事件（`{event, article_id, updated_at}`）给 Agent，Agent 仅拉取该单篇文章增量更新 BM25 与 pgvector；保留简单的按 `updated_at` 游标全量重建命令作为兜底。

---

### 决策 5：状态单一真源（消除双写分裂）

| 数据 | 唯一真源 | 职责说明 |
| :--- | :--- | :--- |
| 业务数据（文章/用户/权限/审计日志） | Rust PostgreSQL | 业务读写、RBAC 鉴权、`Idempotency-Key` 幂等记录 |
| 前端展示用聊天记录与会话列表 | Rust PostgreSQL（`conversation` + `chat_message`） | 仅存“用户发了什么 / 助手最终回复了什么 / 附带卡片”，精简掉 `pending_action` / `agent_task` / `chat_summary` 等执行态胶水表 |
| Agent 执行态、工具轨迹、HITL 挂起态 | Agent PostgreSQL（LangGraph `AsyncPostgresSaver`） | 以 `thread_id = f"u{uid}:c{conv_id}"` 为键；审批恢复、断点续跑完全交由 LangGraph 原生管理 |

---

### 决策 6：简洁原则型 System Prompt

- System Prompt 控制在 **500~800 字以内**，分 3 个清晰段：
  1. **角色与语气**（猫娘/不同身份称呼，简洁自然）；
  2. **核心行动原则**（5~6 条高层次原则：优先一步查清、如实引用不编造、写操作交由系统审批卡、不确定直接简短追问）；
  3. **当前角色能力边界**（由服务端注入的 3 行精简事实，不再倾倒巨型 JSON）。
- **彻底删除**针对单个评测用例打的细碎法条补丁。

---

## 4. 风险与应对

| 风险 | 应对策略 |
| :--- | :--- |
| **v2 双仓重写周期较长，影响线上站点** | 线上冻结 v0.3 稳定运行；双仓均从干净基线切出 `v2` 分支并行开发，验收达标后单次灰度切流，保留一键回滚到 v0.3 release 的能力。 |
| **简化校验后出现链接幻觉** | 依靠 `read_article` / `search_articles` 返回清晰规范的 Markdown 链接 + 简洁 Prompt 约束；若确需防错，仅在前端渲染层做温和校验或附来源卡片，不阻断流式输出。 |
| **`deepseek-v4.1-flash` 复杂管理任务参数填错** | 粗粒度工具内部用 Pydantic 提供清晰、可自纠的短错误提示（告诉模型缺了什么字段），由原生 LangGraph 循环自然重试 1 次，不中断任务。 |
