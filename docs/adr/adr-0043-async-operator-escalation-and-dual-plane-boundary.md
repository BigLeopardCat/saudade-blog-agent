# ADR-0043：双面职责边界与非阻塞异步运营协作协议（Async Escalation Protocol）

- **状态**：已采纳（Phase 1–3 全量落地）
- **日期**：2026-12-25
- **修订**：[ADR-0042](adr-0042-autonomous-steward.md)（将深度运营分析与规划职责收敛至外部 MCP Control Plane，保留站内轻运维与共享记忆/台账）
- **前置**：[ADR-0040](adr-0040-v2-architecture.md)（极简内核）、[ADR-0041](adr-0041-v2.1-runtime-convergence.md)（Run 模型与 `domain_event` Outbox）、[ADR-0042](adr-0042-autonomous-steward.md)（常驻管家台账、运营记忆与提案池）
- **核心目标**：确立站内对话 Agent 与外部运营 MCP（如 Gemini）的清晰职责边界，并定义一套**非阻塞、防滥用、KV Cache 友好**的跨 Agent 异步升级与审批回流协议。

---

## 1. 背景与核心问题

随着站内对话助手（「泠月喵」）与外部博客管理 MCP Server（`/mcp` + OAuth 2.1）同时上线，系统出现了两类典型协作需求与架构张力：

1. **职责定位张力**：
   - 站内「泠月喵」面向公网多角色用户（访客、登录用户、管理员），核心诉求是**低首字延迟（TTFT）、稳定角色人设、高频轻运维与严格公网安全边界**；
   - 外部 MCP 接入的高配推理模型（如站长个人 Gemini）天然适合**长上下文深度复盘、聚合用户意见反馈/异常 Trace、发起漏洞修复与功能开发规划**，扮演“站长分身 / 站点主理人”角色。
   - 若将重规划与跨系统分析能力全部塞入站内对话框，不仅会拖垮轻量模型的延迟与成本，还会扩大公网入口的安全爆炸半径；反之若两边各自为政、记忆割裂，运营规范与站内执行就会频繁漂移。
2. **跨角色实时决策缺口**：
   - 普通用户在与站内「泠月喵」交互时，常会触发需要站长或运营侧拍板的请求（例如特殊权限/服务申请、额度特批、审核申诉等）。
   - 当前流程下，用户只能提交静态工单后自行去工单页刷进度，无法在对话流内获得“正在向运营申请处理中 → 审批通过自动回传并衔接上下文”的连续体验。
   - 但如果采用同步 RPC 等待外部 Agent 回复，或使用 LangGraph `interrupt()` 挂起整个会话，就会卡死对话线程，且外部 MCP 客户端（如手机端 Gemini）并非 7×24 在线可被 Push 的服务端。

---

## 2. 架构决策一：双面职责分离，单一记忆与事实源共享

采用 **Data Plane（前线执行面）与 Control Plane（策略控制面）分离** 架构，两边**职能解耦，但底层数据与记忆完全共享**：

| 维度 | 站内「泠月喵」（Data Plane） | 外部运营 MCP / Gemini（Control Plane） |
| --- | --- | --- |
| **定位** | 站内前线助手与高频轻运维管家 | 站长分身、站点主理人与问题/功能规划发起者 |
| **受众** | 访客 + 登录用户 + 管理员 | **仅站长本人**（私有 OAuth 2.1 入口） |
| **模型取向** | 轻量快模型（低 TTFT、高 KV Cache 命中） | 高配推理模型（长上下文归纳、复杂规划） |
| **典型职责** | 站内检索问答、自助指引、日常改稿/发说说/单条审核、收集报错与发起异步升级申请 | 聚合用户反馈/报错工单/异常 Trace/低分对话 → 聚类共性问题 → 发起缺陷修复与新功能规划提案（写入 `steward_proposal`） |
| **安全边界** | 面向公网，严禁触及研发流与高危无审批变更 | 私有控制面，只读汇聚线上信号并起草结构化提案，经站长拍板后流转 |

### 共享大脑约定
- **共享 `steward_memory`**：外部 MCP 写入的运营偏好、审核口径与站点规范（`active=true`），在站内管理员对话首轮由 `EphemeralContextMiddleware` 精简注入（上限 5~8 条、保持前缀稳定），并向站内管理员暴露 `ops_memory` 工具，实现两边规则实时一致。
- **共享 `steward_ledger` 与 `steward_proposal`**：站内巡检、异常反馈与外部 MCP 发起的规划提案写入同一套 PostgreSQL 台账与提案池，避免双份状态。

---

## 3. 架构决策二：非阻塞异步运营协作协议（Async Escalation Protocol）

不引入重型 P2P Agent-to-Agent 同步 RPC 协议，也不使用 LangGraph 阻塞式 `interrupt()` 锁死用户会话，而是基于现有 **`support_case` + `domain_event` Outbox + `chat_completions` + `EphemeralContextMiddleware`** 构建异步信箱式协作协议。

### 3.1 端到端交互流

```mermaid
sequenceDiagram
    participant U as 登录用户
    participant W as 对话框 UI (Widget)
    participant A as 站内「泠月喵」Agent
    participant R as Rust 后端 (限流/工单/Outbox)
    participant O as 运营侧 (MCP / 自动预审 Worker)

    U->>W: 提出需要运营审批/介入的诉求
    W->>A: 正常发起对话轮次
    A->>R: request_operator_decision(category, summary, action)
    R->>R: 四层频控校验 + 落库 support_case(status=pending) + 写 domain_event
    R-->>A: 立即返回 {case_id, status: "pending", expires_at}
    A-->>W: 正常结束本轮回复 + 渲染「⏳ 运营处理中」非阻塞挂起卡
    Note over U,W: 用户可继续自由对话，会话线程完全不被阻断

    R-->>O: Webhook / 站内提醒 或 游标拉取 domain_event
    O->>R: 审查脱敏案情并提交决议 (approve / reject / reply)
    R->>R: 原子更新状态 + 写入 chat_completions 与 user_notification
    R-->>W: 前端同步挂起卡翻转为「✅ 运营已批复 / 意见…」

    U->>W: 下一轮继续发消息
    W->>A: 新一轮请求
    A->>A: EphemeralContextMiddleware 注入未消费的运营回执并标记已消费
    A-->>W: 自然衔接审批结果继续服务（历史前缀 KV Cache 零破坏）
```

### 3.2 数据模型：复用 `support_case` 而非另建孤立表

为保证后台工单工作台、MCP 运营视图与站内对话共享同一套审计与状态真源，直接在现有 `support_case` 上扩展 5 个可选协作字段：

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `conversation_id` | `INTEGER NULL` | 发起升级的站内对话 ID，用于结果回推与上下文注入定位 |
| `source_trace_id` | `VARCHAR(64) NULL` | 发起轮次的 `trace_id`，便于站长与外部 MCP 溯源 |
| `escalation_mode` | `VARCHAR(24) NOT NULL DEFAULT 'manual'` | `manual`（常规工单）\| `async_chat`（对话内异步协作挂起） |
| `expires_at` | `TIMESTAMPTZ NULL` | 协作挂起有效期（如 30min 提示转常规跟进，24h 自动超时归档） |
| `context_injected_at` | `TIMESTAMPTZ NULL` | 回执注入目标会话上下文的时间戳（`NULL` 表示待注入，确保只消费一次） |

### 3.3 状态机与超时兜底

```mermaid
stateDiagram-v2
    [*] --> pending: 用户 Agent 发起升级
    pending --> in_review: 运营侧签收/查看
    pending --> approved: 运营/白名单规则通过
    pending --> rejected: 运营驳回并附意见
    in_review --> approved: 运营批准
    in_review --> rejected: 运营驳回
    in_review --> replied: 运营给出补充意见
    pending --> expired: 超过 TTL 未处理(转常规工单)
    approved --> [*]
    rejected --> [*]
    replied --> [*]
    expired --> [*]
```

- **非阻塞承诺**：工具 `request_operator_decision` 必须在单次 HTTP 往返内返回 `case_id`，禁止等待运营响应。
- **挂起卡生命周期**：前端通过现有 `chat_completions` / 通知事件监听状态变化，状态终结后就地更新卡片文案（不再常驻 loading）。
- **超时降级**：超过短窗口（如 30 分钟）仍为 `pending`，前端卡片自动切换为温和提示「已转为常规工单持续跟进，结果将通过站内通知送达」；超过 `expires_at`（24 小时）不再自动注入对话上下文，避免陈旧事件污染新话题。

### 3.4 KV Cache 友好型上下文注入策略

若运营决议到来时直接向 PostgreSQL Checkpoint 插入或改写历史消息，会导致后续轮次的 Prompt 前缀哈希变化，破坏 LLM KV Cache 命中率。因此采用**尾部临时注入 + 幂等消费**策略：

1. 用户在 `conversation_id` 发起下一轮对话时，`EphemeralContextMiddleware` 查询该会话 `escalation_mode = 'async_chat'`、`status IN ('approved','rejected','replied')` 且 `context_injected_at IS NULL`（未过期）的记录（上限 3 条）。
2. 将精简决议（`case_id`、`status`、运营脱敏意见，单条 ≤ 300 字）追加至**本轮动态尾部上下文块**（位于静态 System Prompt 与历史消息之后）。
3. 本轮模型调用成功后原子回写 `context_injected_at = now()`，保证**至多注入一次**，且不破坏任何历史前缀缓存。

---

## 4. 运营侧消费演进：V1 人工/MCP 批复 → V2 白名单半自动秒批

- **V1（默认、零额外 Token）**：
  - `support_case.escalated` 写入 `domain_event` → 触发 Webhook/站内提醒通知站长；
  - 站长在外部 MCP（Gemini）调用 `ops_list_escalations` 查看案情与建议，确认后调用 `ops_resolve_escalation` 批复。
  - 同样由外部 MCP 新增 `ops_feedback_digest` 工具，聚合近期报错工单、低分对话、RAG 零命中查询与 Watchdog 台账，辅助站长发起功能规划或漏洞修复提案。
- **V2（可选演进，白名单规则自动预审）**：
  - 在 `saudade-scheduler` 常驻进程中增加独立 **Operator Pre-triage Worker**，按 `steward_memory` 中站长显式启用的低风险白名单规则（如满足特定账号年龄与历史记录的固定额度补充）执行确定性自动放行；
  - 任何未命中白名单、涉及权限变更或不可逆操作的申请，一律保持 `pending` 升级至站长在外部 MCP 拍板。

---

## 5. 反滥用限流与跨 Agent 安全防线

允许用户侧 Agent 触发运营侧工作流，必须防范**额度打穿（DoS / Token 放大攻击）**与**跨 Agent 间接 Prompt Injection**。所有安全护栏均由 Rust 后端硬校验，不依赖提示词自律：

### 5.1 四层硬限流（Rust `governor` + PostgreSQL 强校验）

| 层级 | 默认约束 | 触发后行为 |
| --- | --- | --- |
| **1. 身份门槛** | 仅已登录普通用户与管理员可发起；`VISITOR` / `ZAKO` 禁止调用 | 返回拒绝提示，引导登录或走自助 FAQ |
| **2. 会话并发锁** | 单个 `conversation_id` 同时最多 **1 条** `pending` 挂起请求 | 提示当前已有申请待处理，附原单号，禁止连发 |
| **3. 单用户日配额** | 单用户每 24 小时最多 **3 次**；被驳回后触发 **2 小时**冷却窗 | 返回 `429` 明确剩余等待时间 |
| **4. 全站熔断保护** | 全站每小时最多 **20 次** 实时升级通知（保护外部运营侧与通知通道） | 优雅降级为普通人工工单（不触发高频推送），待站长离线汇总处理 |

### 5.2 跨 Agent 间接 Prompt Injection 隔离

1. **强 Schema 载荷**：用户侧工具仅接受受控结构字段——`category`（后端白名单枚举）、`summary`（≤ 400 字）、`requested_action`（≤ 120 字），严禁透传任意原始历史对话或自由 JSON 指令。
2. **双端脱敏与边界包裹**：入库前与运营侧读出时均执行 `strict` 级脱敏；向外部 MCP 或自动预审模型展示时，强制使用 `<untrusted_visitor_content source="escalation#id">...</untrusted_visitor_content>` 包裹。
3. **运营侧工具最小权限**：自动预审 Worker 仅持有受限白名单动作能力；任何高危操作（删数据、改角色、发公告、改配置）必须由站长本人在外部 MCP 显式确认。

---

## 6. 与看板娘前端演进的衔接

- 短期内（面试演示期），看板娘仍按现有双仓 `widget.lock.json` 模式工作，非阻塞挂起卡复用 `chat-stream.js` 现有的 `chat_completions` 事件通道。
- 面试结束后，计划将看板娘前端并入 `Saudade-Blog` 主仓统一维护：
  1. 先迁目录消除跨仓锁同步摩擦（保持加载策略不变）；
  2. 再将对话面板与挂起卡状态迁入 `React.lazy()` 异步 TS 模块，直接复用 `Runs API`、RTK Query 与 Cookie+CSRF，同时保持 Live2D WebGL 渲染器独立懒加载以维持首屏性能。

---

## 7. 分阶段实施路线

| 阶段 | 核心交付 | 验收标准 |
| --- | --- | --- |
| **Phase 1：共享大脑与运营汇聚** | 站内管理员会话注入 `steward_memory` 并挂载 `ops_memory`；外部 MCP 新增 `ops_feedback_digest` 与 `ops_proposals` | MCP 写入的运营规则在站内管理会话生效；Gemini 可一键拉取反馈摘要并落库提案 |
| **Phase 2：V1 异步协作闭环** | `support_case` 迁移扩展 5 字段；Rust 四层限流与 `support_case.escalated` 事件；用户侧 `request_operator_decision`；前端非阻塞挂起卡；`EphemeralContextMiddleware` 回执注入 | 用户发起后会话不阻塞；运营 MCP 批复后前端翻卡且下一轮上下文准确衔接；四层限流单测全绿 |
| **Phase 3：V2 可选白名单预审** | `saudade-scheduler` 接入确定性白名单规则预审器 + TTL 超时归档任务 | 白名单低风险申请秒级自动闭环；超纲与注入载荷 100% 拦截升级人工 |

---

## 8. 拒绝的替代方案

- **拒绝方案 A：编码 Agent 式自由多 Agent 对话协议** — 复杂度高、循环失控与 Token 放大风险不可控，且站内访客场景不需要多轮自由协商，只需要结构化“申请 → 审批 → 回执”。
- **拒绝方案 B：使用 LangGraph `interrupt()` 挂起用户线程** — 会阻塞该会话的后续普通问答，用户体验差，且与多标签页/多任务并发语义冲突。
- **拒绝方案 C：新建独立的 `agent_escalation` 平行表** — 会导致管理员在后台工单台与协作收件箱两处重复审批，扩展 `support_case` 更符合单一真源原则。

---

## 9. 落地备注（Implementation Notes）

- **Phase 3 V2（2026-12-25）**：
  - Rust 端新增 3 个内部端点（均由 `INTERNAL_MESSAGE_SECRET` 鉴权）：`POST /api/v1/internal/escalations/expire-stale`（超时 24h 自动降级为常规工单并通知）、`GET /api/v1/internal/escalations/pending-pretriage`（返回带账号状态与 30 天驳回/自动通过计数的只读快照）、`POST /api/v1/internal/escalations/{id}/auto-approve`（Rust 侧硬限定 `quota_adjust` 分类并执行真实额度重置 + Outbox 事件 + 站内通知）。
  - Agent 侧新增零 Token 确定性预审器 `agent/v2/steward/pretriage.py` 并接入 `saudade-scheduler` 后台守护线程：默认 **Fail-Closed**（仅当站长在 `steward_memory` 显式启用 `pretriage.quota_adjust` 规则时才自动放行），命中越权或注入特征一律拦留人工审理并全量写入 `steward_ledger` 审计台账。
